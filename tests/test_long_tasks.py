import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.chat_fixture import _text_message, _tool_message, write_character
from tests.file_tool_fixture import file_tool_options
from veil.autonomy.long_tasks import LongTaskStore
from veil.chat.request_context import model_tool_result
from veil.core.agent_types import RequestFailed
from veil.core.veil_agent import Budget, Chat, Store, UserError
from veil.tools.tool_access import ToolBinding, ToolDirectory
from veil.tools.tools_agent import FilesystemTools


class LongTaskTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())) / 'data')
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

    def test_character_can_revise_a_goal_without_losing_progress_or_overwriting_user_pause(self):
        task_id = self.create()
        self.tasks.invoke('quest_update', dict(action='update', task_id=task_id, progress_update='Saved evidence.'))
        revision = self.tasks.read(task_id).get('edit_revision', 0)
        self.tasks.invoke('quest_update', dict(action='create', title='Unrelated', goal='Different project'))
        other = self.tasks.read()
        update = dict(action='update', task_id=task_id, title='Revised title', goal='Revised goal')
        result, state, _ = self.tasks.invoke('quest_update', update)
        self.assertEqual(state, '成功', result)
        reopened = LongTaskStore(self.store, 'peter')
        saved = reopened.read(task_id)
        self.assertEqual((saved['title'], saved['goal']), ('Revised title', 'Revised goal'))
        self.assertEqual(saved['progress'][0]['text'], 'Saved evidence.')
        self.assertEqual(saved['edit_revision'], revision + 1)
        self.assertEqual(reopened.read(other['task_id']), other)
        self.assertEqual(reopened.checkpoint_target('quest_update', update, 'Old title'), task_id)
        with self.assertRaises(ValueError):
            reopened.edit_from_desktop(task_id, {'title': 'Stale user edit', 'expected_revision': revision})
        before = reopened.path.read_bytes()
        self.assertEqual(reopened.invoke('quest_update', dict(update, goal=' '))[1], '被拒绝')
        self.assertEqual(reopened.path.read_bytes(), before)
        reopened.edit_from_desktop(task_id, {'state': 'paused'})
        self.assertEqual(reopened.invoke('quest_update', dict(update, goal='Cannot change paused goal'))[1], '被拒绝')
        self.assertEqual(reopened.read(task_id)['goal'], 'Revised goal')
        reopened.edit_from_desktop(task_id, {'state': 'completed'})
        self.assertEqual(reopened.invoke('quest_update', dict(update, title='Cannot rewrite history'))[1], '被拒绝')
        self.assertEqual(reopened.desktop_detail(task_id)['title'], 'Revised title')

    def test_title_edit_does_not_take_ownership_of_a_character_pause(self):
        task_id = self.create()
        change = dict(action='update', task_id=task_id)
        self.tasks.invoke('quest_update', dict(change, status='paused'))
        self.tasks.edit_from_desktop(task_id, {'title': 'Renamed'})
        reopened = LongTaskStore(self.store, 'peter')
        self.assertEqual(reopened.invoke('quest_update', dict(change, status='active'))[1], '成功')
        reopened.edit_from_desktop(task_id, {'state': 'paused'})
        reopened.edit_from_desktop(task_id, {'title': 'Still paused'})
        self.assertEqual(reopened.invoke('quest_update', dict(change, status='active'))[1], '被拒绝')

    def test_rejected_status_does_not_commit_a_partial_desktop_edit(self):
        from veil.life.life_desktop import edit_desktop_record
        task = self.create()
        chat = SimpleNamespace(long_tasks=self.tasks)
        before = self.tasks.path.read_bytes()
        status, _ = edit_desktop_record(chat, {'id': 'long-task:' + task, 'title': 'New', 'state': 'invalid'})
        self.assertEqual(status, 400)
        self.assertEqual(self.tasks.path.read_bytes(), before)

    def test_life_edits_keep_new_progress_but_reject_a_stale_title(self):
        from veil.life.life_desktop import edit_desktop_record
        task_id = self.create()
        chat = SimpleNamespace(long_tasks=self.tasks)
        stale = {'id': 'long-task:' + task_id, 'title': 'Original', 'content': 'Edit', 'expected_revision': 0}
        self.tasks.invoke('quest_update', {'action': 'update', 'task_id': task_id, 'progress_update': 'Done A'})
        status, result = edit_desktop_record(chat, dict(stale, title='New plan'))
        self.assertEqual(status, 200, result)
        self.assertEqual(result['record']['progress'][0]['text'], 'Done A')
        chat.long_tasks = LongTaskStore(self.store, 'peter')
        self.assertEqual(edit_desktop_record(chat, stale)[0], 400)
        self.assertEqual(edit_desktop_record(chat, dict(id=stale['id'], expected_revision=0, state='completed'))[0], 400)
        self.assertEqual(chat.long_tasks.read()['status'], 'active')
        self.assertEqual(chat.long_tasks.read()['title'], 'New plan')

    def test_lan_can_complete_from_life_page_without_typing_evidence(self):
        from veil.life.life_desktop import edit_desktop_record
        task_id = self.create()
        chat = SimpleNamespace(long_tasks=self.tasks)
        result, state, _ = self.tasks.invoke('quest_update', {
            'action': 'update', 'task_id': task_id, 'status': 'completed'})
        self.assertEqual(state, '被拒绝', result)
        status, response = edit_desktop_record(chat, {'id': 'long-task:' + task_id, 'state': 'completed'})
        self.assertEqual(status, 200, response)
        self.assertEqual(json.loads(self.tasks.invoke('quest_check', {'action': 'current'})[0])['tasks'], [])
        current = self.tasks.history()[0]
        self.assertEqual(current['completion_evidence'], '用户手动标记完成。')
        update = dict(action='update', task_id=current['task_id'], status='active')
        self.assertEqual(self.tasks.invoke('quest_update', update)[1], '成功')
        task = self.tasks.read(task_id)
        self.assertEqual(task['progress'][-1]['text'], current['completion_evidence'])
        self.assertGreater(task['edit_revision'], current['edit_revision'])

    def test_stale_life_page_cannot_complete_a_task_paused_in_another_view(self):
        from veil.life.life_desktop import edit_desktop_record
        task_id = self.create()
        chat = SimpleNamespace(long_tasks=self.tasks)
        view = {'id': 'long-task:' + task_id, 'expected_revision': 0}
        status, result = edit_desktop_record(chat, dict(view, state='paused'))
        self.assertEqual(status, 200, result)
        self.assertEqual(edit_desktop_record(chat, dict(view, state='completed'))[0], 400)
        self.assertEqual(self.tasks.read()['status'], 'paused')
        view['expected_revision'] = result['record']['revision']
        self.assertEqual(edit_desktop_record(chat, dict(view, state='active'))[0], 200)
        self.assertEqual(self.tasks.read()['status'], 'active')

    def test_two_unfinished_tasks_keep_independent_progress_after_restart(self):
        task_id = self.create()
        result, state, _ = self.tasks.invoke('quest_update', {
            'action': 'create', 'title': 'Replacement', 'goal': 'New goal'})
        self.assertEqual(state, '成功', result)
        self.tasks = LongTaskStore(self.store, 'peter')
        current = json.loads(self.tasks.invoke('quest_check', {'action': 'current'})[0])['tasks']
        self.assertEqual(len(current), 2)
        second = current[0]['task_id']
        self.tasks.edit_from_desktop(second, {'state': 'paused'})
        _, state, _ = self.tasks.invoke('quest_update', {
            'action': 'update', 'task_id': task_id, 'progress_update': 'Part one is in lab/part-one.md.',
            'next_step': 'Write part two.'})
        self.assertEqual(state, '成功')
        saved = self.tasks.read()
        self.assertEqual(saved['progress'][0]['text'], 'Part one is in lab/part-one.md.')
        self.assertEqual(saved['next_step'], 'Write part two.')
        self.assertEqual(self.tasks.read(second)['status'], 'paused')
        self.assertEqual(self.tasks.read(second)['progress'], [])
        from veil.life.life_desktop import desktop_records, edit_desktop_record
        from veil.life.life_records import LifeRecords
        chat = SimpleNamespace(long_tasks=self.tasks, life_records=LifeRecords(self.store, 'peter'))
        visible = {row['title']: row for row in desktop_records(chat)['records'] if row.get('source') == 'long_task_update'}
        self.assertEqual(set(visible), {'Replacement', 'Three-part study'})
        other = visible['Replacement']
        self.assertFalse(other['read_only'])
        status, _ = edit_desktop_record(chat, dict(id=other['id'], expected_revision=other['revision'], state='completed'))
        self.assertEqual(status, 200)
        self.tasks.edit_from_desktop(task_id, {'title': 'Still working'})
        reopened = LongTaskStore(self.store, 'peter')
        self.assertEqual(reopened.desktop_detail(second)['status'], 'completed')
        self.assertEqual(reopened.read(task_id)['next_step'], 'Write part two.')

    def test_completed_goal_moves_to_history_and_remains_citable(self):
        from veil.brain.learned_context import LearnedContext
        from veil.chat.turn import TurnState
        turn = TurnState()
        first = self.create()
        self.tasks.invoke('quest_update', dict(action='create', title='Second', goal='Write B'), turn=turn)
        second = turn.goal_id
        from veil.tools.job_control import retained_output_hint
        status = self.tasks.invoke('quest_check', dict(action='status'), turn=turn)[0]
        self.assertIn('task_id=' + second, retained_output_hint(status))
        self.tasks.invoke('quest_update', dict(action='update', task_id=first, status='completed',
                                               progress_update='Report A saved'), turn=turn)
        self.assertEqual(turn.goal_id, second)
        reopened = LongTaskStore(self.store, 'peter')
        def check(action, **args):
            text, state, _ = reopened.invoke('quest_check', dict(action=action, **args), owner=True)
            self.assertEqual(state, '成功', text)
            return json.loads(text)
        self.assertEqual([row['task_id'] for row in check('current')['tasks']], [second])
        self.assertEqual(check('detail')['task_id'], second)
        archived = check('history')['tasks'][0]['task_id']
        self.assertEqual(archived, first)
        self.assertIn('Report A saved', check('detail', task_id=archived)['text'])
        reopened.invoke('quest_update', dict(action='update', task_id=second, progress_update='B underway'))
        profile = LearnedContext(self.store.root, 'peter', {'file': 'learned-context.json'})
        profile.invoke('ongoing', dict(action='add', text='Follow report A'))
        key = profile.build_prompt()['ongoing'].split('[active ')[1].split(']')[0]
        result, state, _ = profile.invoke('ongoing', dict(action='complete', id=key, sources=['long_task:' + archived]))
        self.assertEqual(state, '成功', result)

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

    def test_interleaved_goals_retry_only_their_own_archived_ordinal(self):
        from veil.autonomy.long_tasks import MAX_PROGRESS_ITEMS

        a, b = self.create(), self.create()
        def add(key, number):
            self.tasks.invoke('quest_update', dict(action='update', task_id=key, progress_update=f'{key}:{number}'))

        for step in range(MAX_PROGRESS_ITEMS):
            add(a, step)
            add(b, step)
        with patch('veil.autonomy.long_tasks.atomic_write_bytes', side_effect=OSError('snapshot unavailable')):
            with self.assertRaises(UserError):
                add(a, MAX_PROGRESS_ITEMS)
        add(b, MAX_PROGRESS_ITEMS)
        add(a, MAX_PROGRESS_ITEMS)
        reopened = LongTaskStore(self.store, 'peter')
        for key in (a, b):
            self.assertEqual([row['text'] for row in reopened.desktop_detail(key)['progress']],
                             [f'{key}:{step}' for step in range(MAX_PROGRESS_ITEMS + 1)])
        archive = self.store.read('peter/long-task-progress-archive.jsonl')
        self.assertCountEqual([(row['task_id'], row['number']) for row in archive], [(a, 1), (b, 1)])

    def test_failed_completion_stays_out_of_history_and_retry_after_other_goal_is_idempotent(self):
        a, b = self.create(), self.create()
        def finish(key):
            return self.tasks.invoke('quest_update', dict(action='update', task_id=key,
                                     status='completed', progress_update='Saved final file.'))

        with patch('veil.autonomy.long_tasks.atomic_write_bytes', side_effect=OSError('snapshot unavailable')):
            with self.assertRaises(UserError):
                finish(a)
        self.assertEqual(self.tasks.find(a)['status'], 'active')
        self.assertEqual(self.tasks.history(), [])
        finish(b)
        with patch('veil.autonomy.long_tasks.now', return_value='2031-01-02T11:00:00+08:00'):
            finish(a)
        self.assertEqual(self.tasks.read_all(), {})
        self.assertCountEqual([r['task_id'] for r in self.store.read('peter/long-task-history.jsonl')], [a, b])
        self.assertEqual(self.tasks.find(a)['completion_evidence'], 'Saved final file.')

    def test_old_single_task_state_is_not_rewritten_at_startup(self):
        key = self.create()
        self.tasks.path.write_text(json.dumps(self.tasks.read(key)), encoding='utf-8')
        before = self.tasks.path.read_bytes()
        with self.assertRaises(UserError):
            LongTaskStore(self.store, 'peter')
        self.assertEqual(self.tasks.path.read_bytes(), before)

    def test_full_progress_rolls_oldest_into_archive_instead_of_refusing(self):
        from veil.autonomy.long_tasks import MAX_PROGRESS_ITEMS
        task_id = self.create()
        for index in range(MAX_PROGRESS_ITEMS + 2):
            if index == MAX_PROGRESS_ITEMS:
                with patch.object(self.tasks, '_save', side_effect=UserError('write failed')):
                    with self.assertRaises(UserError):
                        self.tasks.invoke('quest_update', {'action': 'update', 'task_id': task_id, 'progress_update': 'retry'})
                self.assertEqual(len(json.loads(self.tasks.status_text(detail=True))['progress']), index)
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
        from veil.life.life_desktop import edit_desktop_record
        _, detail = edit_desktop_record(SimpleNamespace(long_tasks=self.tasks), {'find': 'long-task:' + task_id})
        self.assertEqual(detail['record']['progress'], all_steps)
        self.assertEqual([r['text'] for r in all_steps], [f'Step {i} done.' for i in range(MAX_PROGRESS_ITEMS + 2)])
        from veil.tools.job_control import retained_output_hint
        hint = retained_output_hint(self.tasks.status_text())
        self.assertIn(f'quest_check(action=detail, task_id={task_id})', hint)
        self.assertEqual(len(progress), MAX_PROGRESS_ITEMS)
        self.assertEqual(progress[-1]['text'], f'Step {MAX_PROGRESS_ITEMS + 1} done.')
        archive = self.store.read('peter/long-task-progress-archive.jsonl')
        self.assertEqual([row['text'] for row in archive], ['Step 0 done.', 'Step 1 done.'])
        self.assertEqual(archive[0]['task_id'], task_id)

    def test_unmigrated_pending_task_refuses_startup_without_altering_data(self):
        self.create()
        task = self.tasks.read()
        task['pending_action'] = {'tool': 'write_file', 'target': 'lab/old.txt',
                                  'started_at': task['created_at']}
        self.tasks.path.write_text(json.dumps({'tasks': [task]}), encoding='utf-8')
        before = self.tasks.path.read_bytes()
        with self.assertRaisesRegex(UserError, '322d299c'):
            LongTaskStore(self.store, 'peter')
        self.assertEqual(self.tasks.path.read_bytes(), before)

    def test_unmigrated_archived_pending_task_is_not_executable(self):
        task_id = self.create()
        old = {**self.tasks.read(), 'task_id': 'old', 'pending_action': {'tool': 'append_file'}}
        self.store.append('peter/long-task-history.jsonl', old)
        archive = self.store.root / 'peter/long-task-history.jsonl'
        before = archive.read_bytes()
        reopened = LongTaskStore(self.store, 'peter')
        self.assertEqual(reopened.read()['task_id'], task_id)
        self.assertEqual(reopened.invoke('quest_check', {'action': 'detail', 'task_id': 'old'}, owner=True)[1], '\u88ab\u62d2\u7edd')
        self.assertIn('incomplete', reopened.invoke('quest_check', {'action': 'detail', 'task_id': 'old'}, owner=True)[0])
        self.assertEqual(archive.read_bytes(), before)

    def test_old_null_pending_marker_and_current_tasks_keep_working(self):
        task_id = self.create()
        task = {**self.tasks.read(), 'pending_action': None}
        self.tasks.path.write_text(json.dumps({'tasks': [task]}), encoding='utf-8')
        reopened = LongTaskStore(self.store, 'peter')
        self.assertEqual(reopened.invoke('quest_check', {'action': 'status'})[1], '成功')
        self.assertNotIn('pending_action', json.loads(reopened.status_text()))
        self.assertEqual(reopened.invoke('quest_update', {'action': 'update', 'task_id': task_id,
                         'status': 'completed', 'progress_update': 'Result confirmed'})[1], '成功')

    def tool_character(self):
        return write_character(self.store.root.parent, role='peter', input_tokens=32768, output_tokens=80,
                                    config='''[tools]
enabled = true
max_steps = 6
max_output_tokens = 80
max_result_bytes = 4096
''')

    def test_chat_goal_edit_asks_before_changing_handwritten_text(self):
        from tests.test_chat import _make_local_sdk_model

        cfg = self.tool_character()
        key = self.create()
        for decision in ('n', 'stopped', 'stale', 'y'):
            self.tasks.edit_from_desktop(key, dict(content='Handwritten goal'))
            self.tasks.invoke('quest_update', dict(action='update', task_id=key, progress_update='Progress saved.'))
            prompts = []

            def responses():
                def call(name, args):
                    message = dict(role='assistant', content=None, tool_calls=[dict(type='function', id=name,
                                   function=dict(name=name, arguments=json.dumps(args)))])
                    return None, {'choices': [dict(index=0, finish_reason='tool_calls', message=message)]}

                yield call('quest_check', dict(action='status'))
                receipt = next(m['content'] for m in reversed(sent[-1]['messages']) if m['role'] == 'tool')
                visible, _ = json.JSONDecoder().raw_decode(receipt[receipt.index('{'):])
                self.assertEqual(visible['goal'], 'Handwritten goal')
                yield call('quest_update', dict(action='update', task_id=visible['task_id'], goal='Replacement'))
                yield 'Checked.', {}

            def approve(prompt):
                self.assertIn(key, prompt)
                self.assertIn('Handwritten goal', prompt)
                self.assertIn('Replacement', prompt)
                prompts.append(prompt)
                if decision == 'stale':
                    self.tasks.edit_from_desktop(key, dict(content='Newer user save'))
                if decision == 'stopped':
                    chat.user_stop.set()
                return 'n' if decision == 'n' else 'y'

            client, model, sent = _make_local_sdk_model(self.store.root.parent, cfg, responses())
            with client:
                chat = Chat(cfg, self.store, Budget(self.store), model, approval=approve, output=lambda *_: None)
                if decision == 'stopped':
                    with self.assertRaises(RequestFailed):
                        chat.send('Revise the current goal.')
                else:
                    chat.send('Revise the current goal.')
            self.assertEqual(len(prompts), 1)
            current = LongTaskStore(self.store, 'peter').read(key)
            expected = 'Replacement' if decision == 'y' else 'Newer user save' if decision == 'stale' else 'Handwritten goal'
            self.assertEqual(current['goal'], expected)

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
        self.assertIsNone(saved.get('pending_action'))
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
        self.assertIsNone(chat.long_tasks.read().get('pending_action'))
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
        saved = resumed.long_tasks.find(task_id)
        self.assertEqual(reply, 'Fictional task completed.')
        self.assertEqual(saved['status'], 'completed')
        self.assertEqual([row['text'] for row in saved['progress']], progress)
        self.assertEqual(saved['completion_evidence'], evidence)
        self.assertIsNone(saved.get('pending_action'))
        self.assertEqual([row for row in self.store.read('peter/tools.jsonl')
                          if row.get('tool') == 'scribble' and row.get('state') == '成功'], writes)
        reopened = LongTaskStore(self.store, 'peter')
        self.assertIsNone(reopened.read())
        self.assertEqual(reopened.find(task_id), saved)
        current = reopened.history()[0]
        self.assertEqual(current['completion_evidence'], evidence)
        self.assertEqual(reopened.summary(current)['progress'], evidence)
        self.assertEqual(reopened.invoke('quest_update', {
            **completion, 'progress_update': 'Must not overwrite original evidence'})[1], '被拒绝')
        self.assertIsNone(reopened.read())
        self.assertEqual(reopened.find(task_id), saved)
        self.assertEqual(reopened.invoke('quest_update', {
            'action': 'create', 'title': 'Next fictional task', 'goal': 'Not blocked by the completed one.'})[1], '成功')
        archive = LongTaskStore(self.store, 'peter')
        history = json.loads(archive.invoke('quest_check', {'action': 'history'}, owner=True)[0])
        ref = history['tasks'][0]
        args = dict(action='detail', task_id=ref['task_id'])
        self.assertEqual(archive.invoke('quest_check', args, task_control=True)[1], '被拒绝')
        page = json.loads(archive.invoke('quest_check', args, owner=True)[0])
        self.assertEqual(json.loads(page['text'])['completion_evidence'], evidence)
        from veil.life.life_desktop import desktop_records
        from veil.life.life_records import LifeRecords
        life = desktop_records(SimpleNamespace(long_tasks=archive, life_records=LifeRecords(self.store, 'peter')))
        old = next(row for row in life['records'] if row['id'] == 'long-task:' + ref['task_id'])
        self.assertEqual(old['progress'][-1]['text'], evidence)
        archive.edit_from_desktop(task_id, {'state': 'active', 'expected_revision': old['revision']})
        self.assertEqual(archive.read(task_id)['progress'][-1]['text'], evidence)

if __name__ == '__main__':
    unittest.main()
