import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

from veil.autonomy.long_tasks import LongTaskStore
from veil.tools.tools_agent import FilesystemTools
from veil.chat.request_context import model_tool_result
from veil.core.agent_types import RequestFailed
from veil.core.veil_agent import Budget, Chat, Store, UserError, load_character


class LongTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')
        self.tasks = LongTaskStore(self.store, 'peter')

    def create(self):
        result, state, _ = self.tasks.invoke('long_task_update', {
            'action': 'create', 'title': 'Three-part study', 'goal': 'Produce three verified sections.'})
        self.assertEqual(state, '成功', result)
        self.assertEqual(model_tool_result('long_task_update', result, state), result)
        self.assertTrue(result.startswith('Long task created with ID '))
        return self.tasks.read()['task_id']

    def test_desktop_edit_keeps_existing_task_and_progress(self):
        task_id = self.create()
        self.tasks.invoke('long_task_update', {'action':'update','task_id':task_id,
                                               'progress_update':'Saved evidence.'})
        edited = self.tasks.edit_from_desktop(task_id, 'Renamed', 'Revised goal')
        self.assertEqual(edited['task_id'], task_id)
        self.assertEqual(edited['progress'][0]['text'], 'Saved evidence.')
        self.assertEqual(self.tasks.read()['updated_by'], 'user')

    def test_lan_can_complete_from_life_page_without_typing_evidence(self):
        from veil.life.life_records import edit_desktop_record
        task_id = self.create()
        chat = SimpleNamespace(long_tasks=self.tasks)
        result, state, _ = self.tasks.invoke('long_task_update', {
            'action': 'update', 'task_id': task_id, 'status': 'completed'})
        self.assertEqual(state, '被拒绝', result)
        status, response = edit_desktop_record(chat, {'id': 'long-task:' + task_id, 'state': 'completed'})
        self.assertEqual(status, 200, response)
        self.assertEqual(self.tasks.read()['completion_evidence'], 'Lan 手动标记完成。')

    def test_create_updates_and_refuses_to_replace_unfinished_task(self):
        task_id = self.create()
        result, state, _ = self.tasks.invoke('long_task_update', {
            'action': 'create', 'title': 'Replacement', 'goal': 'New goal'})
        self.assertEqual(state, '被拒绝')
        self.assertIn(task_id, result)
        _, state, _ = self.tasks.invoke('long_task_update', {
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
        _, state, _ = ghost.invoke('long_task_update', {
            'action': 'create', 'title': 'Ghost task', 'goal': 'Separate role task.'})
        self.assertEqual(state, '成功')
        self.assertEqual(self.tasks.read()['title'], 'Three-part study')
        self.assertEqual(ghost.read()['title'], 'Ghost task')

    def test_atomic_write_failure_keeps_previous_valid_snapshot(self):
        self.create()
        previous = self.tasks.read()
        with patch('veil.autonomy.long_tasks.os.replace', side_effect=OSError('simulated interruption')):
            with self.assertRaises(UserError):
                self.tasks._update({'action': 'update', 'task_id': previous['task_id'],
                                    'progress_update': 'This update cannot be committed.'})
        self.assertEqual(self.tasks.read(), previous)

    def test_full_progress_rolls_oldest_into_archive_instead_of_refusing(self):
        from veil.autonomy.long_tasks import MAX_PROGRESS_ITEMS
        task_id = self.create()
        for index in range(MAX_PROGRESS_ITEMS + 2):
            _, state, _ = self.tasks.invoke('long_task_update', {
                'action': 'update', 'task_id': task_id, 'progress_update': f'Step {index} done.'})
            self.assertEqual(state, '成功')
        progress = self.tasks.read()['progress']
        self.assertEqual(len(progress), MAX_PROGRESS_ITEMS)
        self.assertEqual(progress[-1]['text'], f'Step {MAX_PROGRESS_ITEMS + 1} done.')
        archive = self.store.read('peter/long-task-progress-archive.jsonl')
        self.assertEqual([row['text'] for row in archive], ['Step 0 done.', 'Step 1 done.'])
        self.assertEqual(archive[0]['task_id'], task_id)

    def test_legacy_unknown_append_blocks_only_its_target_without_restoring_authority(self):
        task_id = self.create()
        legacy = self.tasks.read()
        legacy['pending_action'] = {
            'tool': 'append_file', 'target': 'lab/old.txt', 'started_at': legacy['created_at'],
            'state': '结果未知', 'verified_in_step': 1,
        }
        self.tasks.path.write_text(json.dumps(legacy), encoding='utf-8')
        reopened = LongTaskStore(self.store, 'peter')
        pending = json.loads(reopened.status_text())['pending_action']

        self.assertIn('unknown outcome', reopened.legacy_replay_refusal('append_file', 'lab/old.txt'))
        self.assertIsNone(reopened.legacy_replay_refusal('append_file', 'lab/new.txt'))
        self.assertIsNone(reopened.legacy_replay_refusal('read_text_file', 'lab/old.txt'))
        _, state, _ = reopened.invoke('long_task_update', {
            'action': 'update', 'task_id': task_id, 'resolve_pending': True,
            'pending_operation_id': pending['operation_id'],
        })
        self.assertEqual(state, '被拒绝')
        _, state, _ = reopened.invoke('long_task_update', {
            'action': 'update', 'task_id': task_id, 'status': 'blocked',
        })
        self.assertEqual(state, '成功')
        self.assertIn('unknown outcome', reopened.legacy_replay_refusal('append_file', 'lab/old.txt'))
        self.assertEqual(reopened.invoke('long_task_update', {
            'action': 'create', 'title': 'Different target', 'goal': 'Write a new fixture.'})[1], '成功')
        self.assertNotEqual(reopened.read()['task_id'], task_id)
        self.assertIn('unknown outcome', reopened.legacy_replay_refusal('append_file', 'lab/old.txt'))
        self.assertIsNone(reopened.legacy_replay_refusal('append_file', 'lab/new.txt'))

    def test_status_tool_returns_only_current_role_state(self):
        self.create()
        text, state, _ = self.tasks.invoke('long_task_status', {})
        self.assertEqual(state, '成功')
        self.assertEqual(json.loads(text)['title'], 'Three-part study')
        self.assertIsNone(LongTaskStore(self.store, 'ghost').read())

    def test_autonomous_chat_checkpoints_side_effect_tool_around_execution(self):
        (self.store.root.parent / 'characters' / 'peter').mkdir(parents=True)
        (self.store.root.parent / 'persona').mkdir()
        (self.store.root.parent / 'persona' / 'peter.md').write_text('Fictional persona', encoding='utf-8')
        character = self.store.root.parent / 'characters' / 'peter' / 'character.toml'
        character.write_text('''name = "Peter"
provider = "fake"
persona = "persona/peter.md"
max_output_tokens = 80
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[tools]
enabled = true
max_steps = 3
max_output_tokens = 80
max_result_bytes = 4096
''', encoding='utf-8')
        cfg = load_character(self.store.root.parent, 'peter')
        fake_tools = SimpleNamespace(
            tools=[SimpleNamespace(name='write_file', description='write in lab', inputSchema={
                'type': 'object', 'properties': {'path': {'type': 'string'}, 'content': {'type': 'string'}}})],
            capability_event=None,
            preview_summary=lambda name, args: args['path'],
            invoke=lambda name, args, approval, *, should_stop: ('Append completed.', '成功', args['path']))
        calls = [SimpleNamespace(id='call-one', function=SimpleNamespace(
            name='write_file', arguments=json.dumps({'operation': 'append', 'path': 'lab/part-one.md', 'content': 'Fictional first section.'}))),]
        class FakeMessage:
            def __init__(self, tool_calls, content):
                self.tool_calls, self.content = tool_calls, content

            def model_dump(self, exclude_none=True):
                value = {'role': 'assistant', 'tool_calls': [
                    {'id': call.id, 'type': 'function', 'function': {
                        'name': call.function.name, 'arguments': call.function.arguments}}
                    for call in self.tool_calls]}
                if self.content is not None:
                    value['content'] = self.content
                return value

        first = FakeMessage(calls, None)
        final = FakeMessage([], 'Saved the first part.')
        model = Mock(side_effect=[(first, 100, 10, 0), (final, 100, 10, 0)])
        budget = Budget(self.store)
        chat = Chat(cfg, self.store, budget, model, tools=fake_tools, output=lambda *_: None)
        self.create()
        request_id, _ = budget.reserve(cfg)

        result, _ = chat._tool_chat([{'role': 'user', 'content': 'Continue the task.'}],
                                    request_id, 0, history_start=0, autonomy=True)

        saved = chat.long_tasks.read()
        self.assertEqual(result, 'Saved the first part.')
        self.assertIsNone(saved['pending_action'])
        receipts = [row for row in self.store.read('peter/tools.jsonl')
                    if row.get('canonical_name') == 'write_file']
        self.assertTrue(receipts)
        self.assertEqual(receipts[-1]['state'], '成功')
        self.assertEqual(receipts[-1]['path'], 'lab/part-one.md')

    def test_autonomous_trace_checkpoints_the_memory_id_not_changed_display_title(self):
        (self.store.root.parent / 'characters' / 'peter').mkdir(parents=True)
        (self.store.root.parent / 'persona').mkdir()
        (self.store.root.parent / 'persona' / 'peter.md').write_text('Fictional persona', encoding='utf-8')
        character = self.store.root.parent / 'characters' / 'peter' / 'character.toml'
        character.write_text('''name = "Peter"
provider = "fake"
persona = "persona/peter.md"
max_output_tokens = 80
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[tools]
enabled = true
max_steps = 3
max_output_tokens = 80
max_result_bytes = 4096
''', encoding='utf-8')
        cfg = load_character(self.store.root.parent, 'peter')
        fake_tools = SimpleNamespace(
            tools=[SimpleNamespace(name='trace', description='edit memory', inputSchema={
                'type': 'object', 'properties': {'bucket_id': {'type': 'string'}, 'content': {'type': 'string'}}})],
            capability_event=None,
            preview_summary=lambda name, args: 'Fictional old title',
            invoke=lambda name, args, approval, *, should_stop: ('Memory changed.', '成功', 'Fictional new title（旧版本已留档）'))
        calls = [SimpleNamespace(id='trace-one', function=SimpleNamespace(
            name='trace', arguments=json.dumps({'bucket_id': 'memory-001', 'content': 'Corrected fictional memory.'}))),]

        class FakeMessage:
            def __init__(self, tool_calls, content):
                self.tool_calls, self.content = tool_calls, content

            def model_dump(self, exclude_none=True):
                return {'role': 'assistant', 'content': self.content, 'tool_calls': [
                    {'id': call.id, 'type': 'function', 'function': {
                        'name': call.function.name, 'arguments': call.function.arguments}}
                    for call in self.tool_calls]}

        model = Mock(side_effect=[(FakeMessage(calls, None), 100, 10, 0),
                                  (FakeMessage([], 'Memory updated.'), 100, 10, 0)])
        budget = Budget(self.store)
        chat = Chat(cfg, self.store, budget, model, tools=fake_tools, output=lambda *_: None)
        self.create()
        request_id, _ = budget.reserve(cfg)

        result, _ = chat._tool_chat([{'role': 'user', 'content': 'Correct the memory.'}],
                                    request_id, 0, history_start=0, autonomy=True)

        saved = chat.long_tasks.read()
        self.assertEqual(result, 'Memory updated.')
        self.assertIsNone(saved['pending_action'])
        from veil.core.facts import stable_hash

        receipts = [row for row in self.store.read('peter/tools.jsonl')
                    if row.get('canonical_name') == 'trace']
        self.assertTrue(receipts)
        self.assertEqual(receipts[0]['target_hash'], stable_hash('memory-001'))
        self.assertEqual(receipts[-1]['state'], '成功')

    def test_completion_at_progress_limit_persists_evidence_and_allows_next_task(self):
        task_id = self.create()
        for index in range(40):
            _, state, _ = self.tasks.invoke('long_task_update', {
                'action': 'update', 'task_id': task_id,
                'progress_update': f'Fictional verified step {index + 1}.'})
            self.assertEqual(state, '成功')

        final_evidence = 'All 40 fictional steps are verified; final artifact is lab/final.md.'
        _, state, _ = self.tasks.invoke('long_task_update', {
            'action': 'update', 'task_id': task_id, 'status': 'completed',
            'progress_update': final_evidence})
        self.assertEqual(state, '成功')

        stored = json.loads(self.tasks.path.read_text(encoding='utf-8'))
        self.assertEqual(stored['status'], 'completed')
        self.assertEqual(len(stored['progress']), 40)
        self.assertEqual([row['text'] for row in stored['progress']],
                         [f'Fictional verified step {index + 1}.' for index in range(40)])
        self.assertEqual(stored['completion_evidence'], final_evidence)

        reopened = LongTaskStore(self.store, 'peter')
        self.assertEqual(reopened.read(), stored)
        status = json.loads(reopened.status_text())
        self.assertEqual(status['completion_evidence'], final_evidence)
        _, state, _ = reopened.invoke('long_task_update', {
            'action': 'update', 'task_id': task_id, 'status': 'completed',
            'progress_update': 'Replacement evidence must not overwrite the first result.'})
        self.assertEqual(state, '被拒绝')
        self.assertEqual(reopened.read(), stored)

        _, state, _ = reopened.invoke('long_task_update', {
            'action': 'create', 'title': 'Next fictional task', 'goal': 'Verify a separate result.'})
        self.assertEqual(state, '成功')
        self.assertEqual(reopened.read()['title'], 'Next fictional task')

    def test_completion_save_failure_keeps_full_active_snapshot(self):
        task_id = self.create()
        for index in range(40):
            _, state, _ = self.tasks.invoke('long_task_update', {
                'action': 'update', 'task_id': task_id,
                'progress_update': f'Fictional verified step {index + 1}.'})
            self.assertEqual(state, '成功')

        before = self.tasks.path.read_bytes()
        previous = self.tasks.read()
        with patch('veil.autonomy.long_tasks.os.replace', side_effect=OSError('simulated interruption')):
            with self.assertRaises(UserError):
                self.tasks.invoke('long_task_update', {
                    'action': 'update', 'task_id': task_id, 'status': 'completed',
                    'progress_update': 'Fictional completion evidence.'})
        self.assertEqual(self.tasks.path.read_bytes(), before)
        self.assertEqual(self.tasks.read(), previous)
        self.assertEqual(self.tasks.read()['status'], 'active')
        self.assertEqual(self.tasks.read().get('completion_evidence', ''), '')

    def test_dispatch_recovers_real_file_effect_after_model_failure_at_progress_limit(self):
        """The fake model chooses calls; checkpointing and file I/O stay real."""
        root = self.store.root.parent
        (root / 'characters' / 'peter').mkdir(parents=True)
        (root / 'persona').mkdir()
        (root / 'persona' / 'peter.md').write_text('Fictional persona', encoding='utf-8')
        (root / 'characters' / 'peter' / 'character.toml').write_text('''name = "Peter"
provider = "fake"
persona = "persona/peter.md"
max_output_tokens = 80
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 32768
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[tools]
enabled = true
max_steps = 6
max_output_tokens = 80
max_result_bytes = 4096
''', encoding='utf-8')
        cfg = load_character(root, 'peter')
        workspace = self.store.root / 'peter' / 'workspace'
        workspace.mkdir(parents=True)
        files = FilesystemTools(root, cfg, self.store)

        def call(name, args, call_id):
            return SimpleNamespace(id=call_id, function=SimpleNamespace(
                name=name, arguments=json.dumps(args)))

        class Message:
            def __init__(self, calls=(), content=None):
                self.tool_calls, self.content = list(calls), content

            def model_dump(self, exclude_none=True):
                return {'role': 'assistant', 'content': self.content, 'tool_calls': [
                    {'id': item.id, 'type': 'function', 'function': {
                        'name': item.function.name, 'arguments': item.function.arguments}}
                    for item in self.tool_calls]}

        budget = Budget(self.store)
        first_model = Mock(side_effect=[
            (Message([call('write_file', {'path': 'checkpoint.txt', 'content': 'FICTIONAL_EFFECT'}, 'write')]), 100, 10, 0),
            RuntimeError('fictional provider disconnect'),
        ])
        chat = Chat(cfg, self.store, budget, first_model, tools=files, approval=lambda _prompt: 'y', output=lambda *_: None)
        task_id = chat.long_tasks.invoke('long_task_update', {
            'action': 'create', 'title': 'Fictional recovery', 'goal': 'Verify exactly once.'})[2]
        task_id = chat.long_tasks.read()['task_id']
        for index in range(40):
            self.assertEqual(chat.long_tasks.invoke('long_task_update', {
                'action': 'update', 'task_id': task_id,
                'progress_update': f'Fictional prior progress {index + 1}.'})[1], '成功')
        request_id, _ = budget.reserve(cfg)
        with self.assertRaisesRegex(RequestFailed, 'RuntimeError'):
            chat._tool_chat([{'role': 'user', 'content': 'Run fictional task.'}], request_id, 0,
                            history_start=0, autonomy=True)
        self.assertTrue((workspace / 'checkpoint.txt').exists(), self.store.read('peter/tools.jsonl'))
        self.assertEqual((workspace / 'checkpoint.txt').read_text(encoding='utf-8'), 'FICTIONAL_EFFECT')
        # Ticket 152: the write returned success before the provider failed, so it is recorded
        # as done and the next run can finish the task without a read-back.
        self.assertIsNone(chat.long_tasks.read()['pending_action'])
        writes = [row for row in self.store.read('peter/tools.jsonl')
                  if row.get('canonical_name') == 'write_file' and row.get('state') == '成功']
        self.assertEqual(len(writes), 1)

        resumed = Chat(cfg, self.store, budget, None, tools=files, approval=lambda _prompt: 'y', output=lambda *_: None)
        resumed.model = Mock(side_effect=[
            (Message([call('long_task_update', {'action': 'update', 'task_id': task_id, 'status': 'completed',
                'progress_update': 'The fictional file was written and reported saved.'}, 'complete')]), 100, 10, 0),
            (Message(content='Fictional task completed.'), 100, 10, 0),
        ])
        request_id, _ = budget.reserve(cfg)
        reply, _ = resumed._tool_chat([{'role': 'user', 'content': 'Resume safely.'}], request_id, 0,
                                      history_start=0, autonomy=True)
        saved = resumed.long_tasks.read()
        self.assertEqual(reply, 'Fictional task completed.')
        self.assertEqual(len(saved['progress']), 40)
        self.assertEqual(saved['completion_evidence'], 'The fictional file was written and reported saved.')
        self.assertIsNone(saved['pending_action'])
        self.assertEqual([row for row in self.store.read('peter/tools.jsonl')
                          if row.get('canonical_name') == 'write_file' and row.get('state') == '成功'], writes)
        reopened = LongTaskStore(self.store, 'peter')
        self.assertEqual(reopened.read(), saved)
        self.assertEqual(reopened.invoke('long_task_update', {
            'action': 'create', 'title': 'Next fictional task', 'goal': 'Not blocked by the completed one.'})[1], '成功')

    def test_completed_task_does_not_disable_other_autonomous_work(self):
        task_id = self.create()
        _, state, _ = self.tasks.invoke('long_task_update', {
            'action': 'update', 'task_id': task_id, 'status': 'completed',
            'progress_update': 'All three verified sections are in the lab.'})
        self.assertEqual(state, '成功')
        saved = self.tasks.read()
        self.assertEqual(saved['completion_evidence'], '')
        self.assertEqual(saved['progress'][-1]['text'], 'All three verified sections are in the lab.')
        self.assertIsNone(self.tasks.legacy_replay_refusal('append_file', 'lab/new-note.md'))


if __name__ == '__main__':
    unittest.main()
