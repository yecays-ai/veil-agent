import json
import os
import tempfile
import threading
import unittest
from decimal import Decimal
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from tests.chat_fixture import write_character
from tests.timeline_support import timeline_payload, without_time
from tests.file_tool_fixture import file_tool_options
from veil.tools import tool_failures
from veil.tools.tools_agent import FilesystemTools, checked_path
from veil.tools.tool_access import LOCAL_TOOL_POLICIES, permitted_tools, tool_policy
from veil.core.facts import stable_hash
from veil.core.veil_agent import (Budget, Chat, RequestFailed, Store, request_byte_size,
                        run_chat)


def stub_tools(*names):
    descriptions = {'read_notes': 'Read', 'scribble': 'Write', 'bubble_up': 'Send',
                    'hold': 'Save a memory', 'mem_shelf': 'List'}
    return Mock(tools=[SimpleNamespace(name=name, description=descriptions.get(name, name), inputSchema={})
                       for name in names], capability_event=None)


class ToolPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()

    def manager(self):
        item = FilesystemTools.__new__(FilesystemTools)
        item.workspace = self.workspace
        item.cfg = SimpleNamespace(id='test', user_name='Lan', tools={'max_result_bytes': 64})
        item.lab = None
        item.lab_max_write_bytes = 200000
        item.workspace_operation_lock = threading.RLock()
        item.store = SimpleNamespace(root=self.root / 'data')
        item.tools = [SimpleNamespace(name=name) for name in LOCAL_TOOL_POLICIES.keys() | {'move_file'}]
        item.host_ready = True
        return item

    def test_only_explicitly_allowed_tools_are_offered_to_model(self):
        server = [SimpleNamespace(name=name, description='desc', inputSchema={})
                  for name in sorted(LOCAL_TOOL_POLICIES.keys() | {'move_file', 'unknown'})]
        result = permitted_tools(server)
        names = {item['function']['name'] for item in result}
        self.assertEqual(names, LOCAL_TOOL_POLICIES.keys())
        self.assertEqual(tool_policy('test_drive'), 'lab')
        self.assertEqual(tool_policy('shell'), 'allow')
        self.assertEqual(tool_policy('scribble'), 'allow')
        self.assertEqual(tool_policy('edit_file'), 'deny')
        self.assertEqual(tool_policy('delete_file'), 'deny')
        self.assertEqual(tool_policy('shove_it'), 'deny')
        self.assertEqual(tool_policy('move_file'), 'deny')
        self.assertEqual(tool_policy('unknown'), 'deny')

    def test_one_read_tool_accepts_a_batch_and_reads_real_host_paths(self):
        manager = self.manager()
        manager.cfg.tools['max_result_bytes'] = 4096
        receipt, state, _ = manager.invoke('scribble', {'path': 'one.txt', 'content': 'alpha'})
        self.assertEqual(state, '成功', receipt)
        self.assertIn('Wrote one.txt', receipt)
        outside = self.root / 'outside.txt'
        outside.write_text('beta', encoding='utf-8')
        from veil.tools.host_files import HOST_FILE_TOOLS
        schemas = permitted_tools([tool for tool in HOST_FILE_TOOLS if tool.name == 'read_notes'])
        self.assertEqual([schema['function']['name'] for schema in schemas], ['read_notes'])
        self.assertIn('paths', schemas[0]['function']['parameters']['properties'])
        args = {'paths': ['one.txt', str(outside)]}
        result, state, _ = manager.invoke('read_notes', args)
        self.assertEqual(state, '部分完成')
        self.assertIn('alpha', result)
        self.assertIn('outside workspace', result)
        self.assertNotIn('beta', result)
        manager.cfg.tools['host_execution'] = True
        result, state, _ = manager.invoke('read_notes', args, owner_host_turn=True)
        self.assertEqual(state, '成功')
        self.assertIn('beta', result)
        self.assertEqual(args, {'paths': ['one.txt', str(outside)]})
        self.assertEqual(manager.invoke('read_notes', {'path': 'one.txt', 'paths': ['one.txt']})[1], '被拒绝')

    def test_path_traversal_and_device_paths_are_rejected(self):
        for value in ('../outside.txt', str(self.root / 'outside.txt'), r'\\?\C:\secret.txt'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                checked_path(self.workspace, value)

    def test_symlink_to_outside_is_rejected(self):
        outside = self.root / 'outside'
        outside.mkdir()
        link = self.workspace / 'escape'
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks are unavailable for this account')
        with self.assertRaises(ValueError):
            checked_path(self.workspace, str(link / 'secret.txt'))

    def test_role_directory_redirection_is_rejected_without_tools_config(self):
        data = self.root / 'data'
        data.mkdir()
        other_role = data / 'other'
        other_role.mkdir()
        try:
            (data / 'test').symlink_to(other_role, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('directory symlinks are unavailable for this account')

        from veil.core.veil_agent import UserError
        with self.assertRaisesRegex(UserError, '角色数据目录被重定向'):
            FilesystemTools(self.root, SimpleNamespace(id='test', user_name='Lan', tools=None), Store(data))

    def journal_manager(self):
        manager = self.manager()
        manager.cfg = SimpleNamespace(id='test', user_name='Lan', tools={'max_result_bytes': 64,
            'persistent_append_file': 'growth-journal.md'})
        manager.grant_path = self.root / 'append-grant.json'
        return manager

    @staticmethod
    def seed_legacy_grant(manager, target):
        stat = target.stat()
        manager.grant_path.write_text(json.dumps({
            'version': 1, 'path': target.name, 'device': stat.st_dev, 'inode': stat.st_ino,
            'ctime_ns': stat.st_ctime_ns, 'size': stat.st_size,
        }), encoding='utf-8')

    def test_lab_write_reports_invalid_text_instead_of_invalid_path(self):
        manager = self.manager()
        result, state, _ = manager.invoke('scribble', {'path': 'note.txt', 'content': '\ud800'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('UTF-8', result)
        self.assertFalse((self.workspace / 'note.txt').exists())
        self.assertEqual(manager.invoke('scribble', {'path': 'note.txt', 'content': '重试'})[1], '成功')
        self.assertEqual((self.workspace / 'note.txt').read_text(encoding='utf-8'), '重试')

    def test_journal_write_requires_consent_and_never_overwrites(self):
        manager = self.journal_manager()
        asked = Mock(return_value='n')
        result, state, path = manager.invoke('scribble',
            {'path': 'growth-journal.md', 'content': 'fictional'}, asked)
        self.assertIn('Lan did not approve', result)
        self.assertEqual(state, '被拒绝')
        asked.assert_called_once()
        allowed = Mock(return_value='y')
        result, state, path = manager.invoke('scribble',
            {'path': 'growth-journal.md', 'content': 'fictional'}, allowed)
        self.assertEqual((result, state, path), ('The new file was created.', '成功', 'growth-journal.md'))
        self.assertEqual((self.workspace / 'growth-journal.md').read_text(encoding='utf-8'), 'fictional')
        (self.workspace / 'growth-journal.md').write_text('old', encoding='utf-8')
        manager.invoke('scribble', {'path': 'growth-journal.md', 'content': 'new'}, allowed)
        self.assertEqual((self.workspace / 'growth-journal.md').read_text(encoding='utf-8'), 'old')

    def test_legacy_append_grant_is_scoped_and_keeps_original_bytes(self):
        target = self.workspace / 'growth-journal.md'
        original = b'# Growth Journal\n\n## 2026-10-19\nfirst\n'
        target.write_bytes(original)
        manager = self.manager()
        manager.cfg = SimpleNamespace(user_name='Lan', tools={'max_result_bytes': 64,
            'persistent_append_file': 'growth-journal.md'})
        manager.grant_path = self.root / 'append-grant.json'
        self.seed_legacy_grant(manager, target)
        restarted = self.manager()
        restarted.cfg = manager.cfg
        restarted.grant_path = manager.grant_path
        no_prompt = Mock(side_effect=AssertionError('grant should survive restart'))
        result, state, _ = restarted.invoke('scribble', {'operation': 'append', 'path': 'growth-journal.md', 'content': '\n## 2026-10-20\nsecond\n'}, no_prompt)
        self.assertEqual(state, '成功')
        self.assertEqual(target.read_bytes(), original + b'\n## 2026-10-20\nsecond\n')
        grant = json.loads(manager.grant_path.read_text(encoding='utf-8'))
        self.assertEqual((grant['ctime_ns'], grant['size']),
                         (target.stat().st_ctime_ns, target.stat().st_size))
        result, state, _ = restarted.invoke('scribble', {'operation': 'append', 'path': 'growth-journal.md', 'content': '\n## 2026-10-21\nthird\n'}, no_prompt)
        self.assertEqual(state, '成功', result)
        self.assertTrue(target.read_bytes().endswith(b'\n## 2026-10-21\nthird\n'))
        no_prompt.assert_not_called()

    def test_authorized_append_never_creates_or_renews_an_invalid_standing_grant(self):
        manager = self.journal_manager()
        manager.cfg.tools['host_execution'] = True
        target = self.workspace / 'growth-journal.md'
        no_prompt = Mock(side_effect=AssertionError('current task already authorizes the append'))
        for record in ('missing', 'malformed', 'stale'):
            with self.subTest(record=record):
                target.write_bytes(b'journal')
                manager.grant_path.unlink(missing_ok=True)
                if record == 'malformed':
                    manager.grant_path.write_bytes(b'{broken')
                elif record == 'stale':
                    self.seed_legacy_grant(manager, target)
                    target.write_bytes(b'journal since grant')
                before = manager.grant_path.read_bytes() if manager.grant_path.exists() else None
                args = {'operation': 'append', 'path': target.name, 'content': '!'}
                self.assertEqual(manager.invoke('scribble', args, no_prompt, owner_host_turn=True)[1], '成功')
                self.assertTrue(target.read_bytes().endswith(b'!'))
                after = manager.grant_path.read_bytes() if manager.grant_path.exists() else None
                self.assertEqual(after, before)
                self.assertEqual(manager.invoke('scribble', args, lambda _: 'n')[1], '被拒绝')
                self.assertFalse(target.read_bytes().endswith(b'!!'))
        no_prompt.assert_not_called()

    def test_confirmed_authorized_append_stays_successful_if_grant_refresh_fails(self):
        manager = self.journal_manager()
        manager.cfg.tools['host_execution'] = True
        target = self.workspace / 'growth-journal.md'
        target.write_bytes(b'journal')
        self.seed_legacy_grant(manager, target)
        args = {'operation': 'append', 'path': target.name, 'content': '!'}
        with patch.object(manager, '_save_append_grant', side_effect=OSError('fixture grant persistence failed')):
            result, state, _ = manager.invoke('scribble', args, owner_host_turn=True)
        self.assertEqual(state, '成功')
        self.assertIn('Do not repeat', result)
        self.assertEqual(target.read_bytes(), b'journal!')

    def test_unconfirmed_authorized_append_does_not_refresh_legacy_grant(self):
        manager = self.journal_manager()
        manager.cfg.tools['host_execution'] = True
        target = self.workspace / 'growth-journal.md'
        target.write_bytes(b'journal')
        self.seed_legacy_grant(manager, target)
        original_grant = manager.grant_path.read_bytes()
        args = {'operation': 'append', 'path': target.name, 'content': '!'}
        with patch('veil.tools.tools_agent.os.fsync', side_effect=OSError('fixture fsync failed')):
            self.assertEqual(manager.invoke('scribble', args, owner_host_turn=True)[1], '结果未知')
        self.assertEqual(manager.grant_path.read_bytes(), original_grant)

    def test_append_to_other_files_is_direct_and_grant_is_limited_to_the_journal(self):
        manager = self.journal_manager()
        other = self.workspace / 'other.md'
        other.write_text('old', encoding='utf-8')
        no_prompt = Mock(side_effect=AssertionError('no approval for the rest of the workspace'))
        result, state, _ = manager.invoke('scribble', {'operation': 'append', 'path': 'other.md', 'content': 'new'}, no_prompt)
        self.assertEqual(state, '成功')
        self.assertEqual(other.read_text(encoding='utf-8'), 'oldnew')
        self.assertFalse(manager.grant_path.exists())
        result, state, _ = manager.invoke('grant_append', {'path': 'other.md'}, lambda _: 'y')
        self.assertEqual(state, '被拒绝')
        self.assertFalse(manager.grant_path.exists())
        journal = self.workspace / 'growth-journal.md'
        journal.write_text('j', encoding='utf-8')
        result, state, _ = manager.invoke('scribble', {'operation': 'append', 'path': 'growth-journal.md', 'content': 'x'}, lambda _: 'n')
        self.assertEqual(state, '被拒绝')
        self.assertIn('Lan did not approve', result)
        self.assertEqual(journal.read_text(encoding='utf-8'), 'j')

    def test_append_never_creates_or_escapes_and_replaced_file_loses_grant(self):
        manager = self.manager()
        manager.cfg = SimpleNamespace(user_name='Lan', tools={'max_result_bytes': 64,
            'persistent_append_file': 'growth-journal.md'})
        manager.grant_path = self.root / 'append-grant.json'
        target = self.workspace / 'growth-journal.md'
        for path in ('missing.md', '../outside.md', 'growth-journal.md'):
            result, state, _ = manager.invoke('scribble', {'operation': 'append', 'path': path, 'content': 'new'}, lambda _: 'y')
            self.assertEqual(state, '被拒绝')
        target.write_text('old', encoding='utf-8')
        self.seed_legacy_grant(manager, target)
        target.unlink()
        target.write_text('replacement', encoding='utf-8')
        result, state, _ = manager.invoke('scribble', {'operation': 'append', 'path': 'growth-journal.md', 'content': 'new'}, lambda _: 'n')
        self.assertEqual(state, '被拒绝')
        self.assertEqual(target.read_text(encoding='utf-8'), 'replacement')

    def test_journal_identity_is_case_insensitive_on_every_platform(self):
        manager = self.journal_manager()
        target = self.workspace / 'Growth-Journal.md'
        target.write_text('keep', encoding='utf-8')
        manager.cfg.tools['persistent_append_file'] = 'growth-journal.md'
        result, state, _ = manager.invoke('scribble', {'path': 'growth-journal.md', 'content': 'replace'})
        self.assertEqual(state, '被拒绝', result)
        self.assertEqual(target.read_text(encoding='utf-8'), 'keep')
        self.seed_legacy_grant(manager, target)
        result, state, _ = manager.invoke('scribble', {'operation': 'append', 'path': 'Growth-Journal.md', 'content': ' note'},
            Mock(side_effect=AssertionError('grant should cover this path')))
        self.assertEqual(state, '成功', result)
        self.assertEqual(target.read_text(encoding='utf-8'), 'keep note')

    def test_append_refuses_file_replaced_between_check_and_open(self):
        manager = self.journal_manager()
        target = self.workspace / 'growth-journal.md'
        target.write_text('original', encoding='utf-8')
        real_open = os.open
        def replace_then_open(path, flags, *args, **kwargs):
            if Path(path).name == target.name:
                target.unlink()
                target.write_text('replacement', encoding='utf-8')
            return real_open(path, flags, *args, **kwargs)
        with patch('veil.tools.tools_agent.os.open', side_effect=replace_then_open):
            result, state, _ = manager.invoke('scribble', {'operation': 'append', 'path': 'growth-journal.md', 'content': 'new'}, lambda _: 'y')
        self.assertEqual(state, '被拒绝')
        self.assertEqual(target.read_text(encoding='utf-8'), 'replacement')

    def test_exclusive_write_refuses_a_file_created_during_approval(self):
        manager = self.journal_manager()
        target = self.workspace / 'growth-journal.md'
        def approve(_):
            target.write_text('racing content', encoding='utf-8')
            return 'y'
        result, state, _ = manager.invoke('scribble',
            {'path': 'growth-journal.md', 'content': 'new content'}, approve)
        self.assertEqual(state, '被拒绝')
        self.assertIn('target already exists', result)
        self.assertEqual(target.read_text(encoding='utf-8'), 'racing content')

    def test_exclusive_create_does_not_overwrite_at_the_open_boundary(self):
        manager = self.journal_manager()
        target = self.workspace / 'growth-journal.md'
        original_open = Path.open
        def racing_open(path, mode='r', *args, **kwargs):
            if mode == 'x' and path.name == target.name:
                with original_open(path, 'w', encoding='utf-8') as handle:
                    handle.write('racing content')
            return original_open(path, mode, *args, **kwargs)
        with patch.object(Path, 'open', racing_open):
            result, state, _ = manager.invoke('scribble',
                {'path': 'growth-journal.md', 'content': 'new content'}, lambda _: 'y')
        self.assertEqual(state, '被拒绝')
        self.assertIn('target already exists', result)
        self.assertEqual(target.read_text(encoding='utf-8'), 'racing content')

    def test_denied_tools_are_refused_and_missing_paths_report_real_error(self):
        manager = self.manager()
        result, state, _ = manager.invoke('move_file', {'source': 'a.txt', 'destination': 'b.txt'})
        self.assertEqual(state, '被拒绝')
        result, state, _ = manager.invoke('read_notes', {'path': 'missing.txt'})
        self.assertEqual(state, '出错')
        self.assertIn('File not found', result)

    def test_result_is_truncated_by_utf8_bytes(self):
        manager = self.manager()
        (self.workspace / 'a.txt').write_text('你' * 40, encoding='utf-8')
        result, state, _ = manager.invoke('read_notes', {'path': 'a.txt'})
        self.assertIn('已截断，共 120 字节', result)
        self.assertLessEqual(len(result.split('\n')[0].encode('utf-8')), 64)
        self.assertEqual(state, '成功')

class ToolLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = write_character(self.root, name='Peter', model='fake', persona='test persona', config='''[tools]
enabled = true
max_steps = 3
max_result_bytes = 200
''')
        self.store = Store(self.root / 'data')
        self.budget = Budget(self.store)

    def message(self, calls=None, content=None, reasoning='thinking'):
        serialized_calls = [{'id': call.id, 'type': 'function', 'function': {
            'name': call.function.name, 'arguments': call.function.arguments}} for call in calls or []]
        payload = {'role': 'assistant', 'content': content, 'tool_calls': serialized_calls}
        if calls:
            payload['reasoning_content'] = reasoning
        return SimpleNamespace(content=content, tool_calls=calls or [], reasoning_content=reasoning,
                               model_dump=lambda exclude_none=True: payload)

    def tool_call(self, name, args, call_id):
        return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=args))

    def assert_completed_tool_calls(self, rows, expected_calls):
        calls = {}
        for row in rows:
            call_id = row.get('call_id')
            self.assertTrue(call_id, 'tool activity entries must share a call_id')
            calls.setdefault(call_id, []).append(row)
        self.assertEqual(len(calls), expected_calls)
        for call_id, events in calls.items():
            with self.subTest(call_id=call_id):
                self.assertEqual([event['state'] for event in events], ['进行中', '成功'])

    def test_configured_reasoning_field_is_not_aliased(self):
        first = self.message([self.tool_call('read_notes', '{"path":"one.txt"}', 'one')])
        first.reasoning = 'provider words'
        final = self.message(content='Here is the summary.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = stub_tools('read_notes')
        tools.invoke.return_value = ('one contents', '成功', 'one.txt')
        self.cfg.provider['reasoning_field'] = 'reasoning'
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('read one'), 'Here is the summary.')
        messages = model.call_args_list[1].args[0]
        assistant = next(message for message in messages
                         if message.get('role') == 'assistant' and message.get('tool_calls'))
        self.assertEqual(assistant.get('reasoning'), 'provider words')
        self.assertNotIn('reasoning_content', assistant)

    def test_chat_appends_to_journal_with_one_off_approval(self):
        self.cfg.tools['persistent_append_file'] = 'growth-journal.md'
        self.cfg.provider['max_input_tokens'] = 32768
        tools = FilesystemTools(self.root, self.cfg, self.store)
        target = tools.workspace / 'growth-journal.md'
        target.write_text('first', encoding='utf-8')
        model = Mock(side_effect=[
            (self.message([self.tool_call('scribble',
                '{"operation":"append","path":"growth-journal.md","content":"\\n## 2026-10-20\\nsecond"}', 'append')]), 120, 30, 0),
            (self.message(content='Second entry added.'), 120, 20, 0)])
        approval = Mock(return_value='y')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, **file_tool_options(tools, store=self.store),
                    approval=approval, output=output.append)
        self.assertEqual(chat.send('Please continue the journal'), 'Second entry added.')
        self.assertEqual(target.read_text(encoding='utf-8'), 'first\n## 2026-10-20\nsecond')
        approval.assert_called_once()
        self.assert_completed_tool_calls(self.store.read('test/tools.jsonl'), 1)

    def test_host_journal_append_preserves_existing_grant_for_autonomous_append(self):
        self.cfg.tools.update(host_execution=True, persistent_append_file='growth-journal.md')
        self.cfg.provider['max_input_tokens'] = 32768
        tools = FilesystemTools(self.root, self.cfg, self.store)
        target = tools.workspace / 'growth-journal.md'
        target.write_bytes(b'original')
        ToolPolicyTests.seed_legacy_grant(tools, target)
        approval = Mock(side_effect=AssertionError('neither an authorized task nor a standing grant should prompt'))

        def append_reply(content, call_id):
            call = self.tool_call('scribble', json.dumps({
                'operation': 'append',
                'path': str(target) if call_id == 'host' else target.name,
                'content': content,
            }), call_id)
            return self.message([call]), 100, 20, 0

        model = Mock(side_effect=[
            append_reply(' owner', 'host'), (self.message(content='Saved owner entry.'), 120, 20, 0),
            append_reply(' wake', 'wake'), (self.message(content='Saved wake entry.'), 120, 20, 0),
        ])
        chat = Chat(self.cfg, self.store, self.budget, model, **file_tool_options(tools),
                    approval=approval, output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        chat.send('I authorize you to append to the local growth journal in this task.')
        self.assertEqual(target.read_bytes(), b'original owner')
        grant = json.loads(tools.grant_path.read_text(encoding='utf-8'))
        self.assertEqual(grant['size'], target.stat().st_size)
        chat.send('Record an autonomous journal entry.', autonomy=True)
        self.assertEqual(target.read_bytes(), b'original owner wake')
        self.assert_completed_tool_calls(self.store.read('test/tools.jsonl'), 2)
        approval.assert_not_called()

    def test_write_to_directory_is_refused_without_an_unknown_diagnostic_receipt(self):
        from urllib.request import Request, urlopen
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub, start_server

        self.cfg.tools['host_execution'] = True
        self.cfg.provider['max_input_tokens'] = 32768
        tools = FilesystemTools(self.root, self.cfg, self.store)
        directory = tools.workspace / 'existing'
        directory.mkdir()
        (directory / 'keep.txt').write_text('keep', encoding='utf-8')
        new_file = tools.workspace / 'new.txt'

        def write(target, call_id):
            call = self.tool_call('scribble', json.dumps({'path': str(target), 'content': 'payload'}), call_id)
            return self.message([call]), 100, 20, 0

        final = (self.message(content='Done checking.'), 120, 20, 0)
        chat = Chat(self.cfg, self.store, self.budget,
                    Mock(side_effect=[write(directory, 'directory'), final, write(new_file, 'file'), final]),
                    **file_tool_options(tools), output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        chat.send('I authorize you to write to the specified existing path.')
        refused = self.store.read('test/tools.jsonl')[-1]
        self.assertIn('path is a directory', refused['detail'])
        self.assertEqual(list(directory.iterdir()), [directory / 'keep.txt'])
        self.assertEqual((directory / 'keep.txt').read_text(encoding='utf-8'), 'keep')

        hub = Hub('Fixture', ActivityState(self.root / 'resident.json'),
                  media_root=self.root / 'media', data_root=self.store.root)
        hub.chat = chat
        hub.busy = False
        server = start_server(hub, 'fixture-token', 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_address[1]}/api/diagnostics/overview'
        with urlopen(Request(url, headers={'X-Token': 'fixture-token'}), timeout=3) as response:
            self.assertEqual(json.load(response)['unverified_actions'], [])
        self.assertEqual(refused['state'], '被拒绝')
        self.assertFalse(refused.get('foreground_unknown'))
        chat.send('I authorize a separate write to the new file.')
        self.assertEqual(new_file.read_text(encoding='utf-8'), 'payload')
        self.assertEqual(self.store.read('test/tools.jsonl')[-1]['state'], '成功')

    def test_verified_execution_controls_retry_and_regeneration_without_its_old_checkpoint(self):
        from veil.chat.processing import prepare_regeneration
        from tests.timeline_support import historical_user_receipt

        self.cfg.tools['host_execution'] = True
        self.cfg.provider['max_input_tokens'] = 32768
        cases = ((retry, executed) for retry in ('retry', 'regenerate') for executed in (True, False))
        for retry, executed in cases:
            with self.subTest(retry=retry, executed=executed):
                files = FilesystemTools(self.root, self.cfg, self.store)
                options = file_tool_options(files)
                directory = options['tools']
                target = files.workspace / f'{retry}-{executed}.txt'
                target.write_text('', encoding='utf-8')
                args = {'operation': 'append', 'path': str(target), 'content': 'entry\n'}
                action = self.message([self.tool_call('scribble', json.dumps(args), 'append')])
                final = self.message(content='Checked the fixture.')
                chat = Chat(self.cfg, self.store, self.budget, self._respond_with_proportional_usage(
                    [action, final, action, final]), **options, output=lambda *_: None)
                self.addCleanup(chat.mcp_services.close)
                dispatch = directory.invoke

                def lost_receipt(*args, **kwargs):
                    if executed:
                        self.assertEqual(dispatch(*args, **kwargs)[1], '成功')
                    return 'Write receipt missing.', '结果未知', target.name

                with patch.object(directory, 'invoke', side_effect=lost_receipt):
                    chat.send('Append one entry to the isolated fixture.')
                original = self.store.read('test/tools.jsonl')[-1]
                self.assertEqual(original['state'], '结果未知')
                historical_user_receipt(self.store, 'test', original['request_id'],
                    original['call_id'], 'executed' if executed else 'not_executed',
                    'Compared the temporary file.')
                chat.investigation.record('Other task', 'unrelated', 'read_notes', {'path': 'other.txt'},
                                          '成功', 'other.txt', 'Unrelated checkpoint.')
                self.assertEqual(chat.investigation.read()['request_id'], 'unrelated')
                if retry == 'retry':
                    chat.send('Please reply now.', persist_user=False, force_reply=True,
                              retry_of_request_id=original['request_id'])
                else:
                    selected = self.store.read(chat.path)[-1]['message_id']
                    chat.send(**prepare_regeneration(chat, selected))
                self.assertEqual(target.read_text(encoding='utf-8'), 'entry\n')
                receipt = self.store.read('test/tools.jsonl')[-1]
                self.assertEqual(receipt['state'], '被拒绝' if executed else '成功')

    def test_real_file_read_records_receipt_hash_and_provider_usage(self):
        self.cfg.provider['max_input_tokens'] = 32768
        tools = FilesystemTools(self.root, self.cfg, self.store)
        (tools.workspace / 'one.txt').write_text('one contents', encoding='utf-8')
        first = self.message([self.tool_call('read_notes', '{"path":"one.txt"}', 'one')])
        final = self.message(content='Here is the summary.')
        responses = [first, final]
        seen = {'n': 0}

        def respond(messages, **kwargs):
            index = seen['n']
            seen['n'] += 1
            return responses[index], max(1, round(request_byte_size(messages, kwargs.get('tools')) * 0.2)), 20, 0, 'stop'

        model = Mock(side_effect=respond)
        chat = Chat(self.cfg, self.store, self.budget, model, **file_tool_options(tools), output=lambda _: None)
        self.addCleanup(chat.mcp_services.close)
        self.assertEqual(chat.send('read one'), 'Here is the summary.')
        self.assertEqual(model.call_args.args[0][-1]['content'], 'one contents')
        started, finished = self.store.read('test/tools.jsonl')
        self.assertEqual((started['state'], finished['state']), ('进行中', '成功'))
        for receipt in (started, finished):
            self.assertEqual(receipt['arguments_hash'], stable_hash({'path': 'one.txt'}))
        self.assertEqual(finished['result_hash'], stable_hash('one contents'))
        self.assertEqual(len(finished['result_hash']), 40)
        rows = self.store.read('test/context-log.jsonl')
        preflight = next(row for row in rows if row.get('kind') == 'chat')
        self.assertFalse(preflight['sent'])
        self.assertEqual(preflight['usage_status'], 'preflight')
        calls = [row for row in rows if row.get('kind') == 'tool_step_context']
        self.assertTrue(calls)
        for row in calls:
            self.assertTrue(row['sent'])
            self.assertEqual(row['usage_status'], 'reported')
            self.assertEqual(row['completion_tokens'], 20)
            self.assertIsInstance(row['latency_seconds'], float)
            self.assertEqual(row['finish_reason'], 'stop')

    def _respond_with_proportional_usage(self, responses):
        seen = {'n': 0}

        def respond(messages, **kwargs):
            index = seen['n']
            seen['n'] += 1
            prompt = max(1, round(request_byte_size(messages, kwargs.get('tools')) * 0.1))
            return responses[index], prompt, 20, 0, 'stop'

        return Mock(side_effect=respond)

    def _tool_loop(self, responses, invoke_result, tool_names=('read_notes',)):
        self.cfg.tools['max_steps'] = max(5, self.cfg.tools.get('max_steps', 3))
        tools = stub_tools(*tool_names)
        tools.preview_summary = Mock(side_effect=lambda name, args: str(args.get('path') or name))
        tools.invoke.return_value = invoke_result
        chat = Chat(self.cfg, self.store, self.budget,
                    self._respond_with_proportional_usage(responses), tools=tools, output=lambda _: None)
        return chat, tools

    def test_repeated_dynamic_and_side_effect_tool_receipts_keep_their_contents(self):
        for name, args, receipt, state in (
            ('skim_page', {'url': 'https://example.invalid'}, 'window text', '成功'),
            ('scribble', {'path': 'one.txt', 'content': 'same'}, 'saved', '成功'),
            ('scribble', {'path': 'one.txt', 'content': 'same'}, 'permission denied', '出错'),
            ('read_notes', {'path': 'one.txt'}, 'boom', '出错'),
        ):
            with self.subTest(tool=name, state=state):
                replies = [self.message([self.tool_call(name, json.dumps(args), f'c{step}')])
                           for step in (1, 2)] + [self.message(content='Done.')]
                chat, tools = self._tool_loop(replies, (receipt, state, 'test path'), tool_names=(name,))
                self.assertEqual(chat.send('try twice'), 'Done.')
                self.assertEqual(tools.invoke.call_count, 2)
                received = chat.model.call_args.args[0]
                results = [m['content'] for m in received if m.get('role') == 'tool']
                self.assertEqual(sum(receipt in text for text in results), 2)
                self.assertFalse(any('Same result as step' in text or 'Same failure as step' in text
                                     for text in results))
                if name == 'skim_page':
                    self.assertFalse(any('No new information in the last two tool batches' in (m.get('content') or '')
                                         for m in received if m.get('role') == 'system'))

    def test_truncated_first_result_is_not_registered_for_dedup(self):
        call = self.tool_call('read_notes', '{"path":"big.txt"}', 'big')
        responses = [self.message([call]), self.message([call]), self.message(content='Done.')]
        chat, tools = self._tool_loop(responses, ('x' * 50000, '成功', 'big.txt'))
        self.assertEqual(chat.send('read big twice'), 'Done.')
        self.assertEqual(tools.invoke.call_count, 2)
        third = chat.model.call_args_list[2].args[0]
        tool_text = [message.get('content') or '' for message in third if message.get('role') == 'tool']
        self.assertFalse(any('Same result as step' in text for text in tool_text))

    def test_verification_after_write_starts_a_fresh_repeat_window(self):
        reads = [self.message([self.tool_call('read_notes', json.dumps({'path': str(i)}), f'r{i}')])
                 for i in range(6)]
        write = self.message([self.tool_call('scribble', '{"path":"draft","content":"new"}', 'save')])
        chat, tools = self._tool_loop(reads + [write] + reads + [self.message(content='Verified.')],
                                      ('ok', '成功', 'draft'), tool_names=('read_notes', 'scribble'))
        self.cfg.tools['max_steps'] = 0
        self.assertEqual(chat.send('Compare, write, verify.'), 'Verified.')
        self.assertEqual(tools.invoke.call_count, 13)

    def test_query_only_calls_do_not_reset_progress(self):
        from veil.tools.tool_facts import call_effect
        for name, read, write in [('ongoing', 'list', 'add'), ('swap_brain', 'inspect', 'select')]:
            self.assertIs(call_effect(name, {'action': read}), False)
            self.assertIs(call_effect(name, {'action': write}), True)

    def test_repeated_read_preserves_receipts_without_deciding_the_next_action(self):
        call = self.tool_call('read_notes', '{"path":"one.txt"}', 'one')
        responses = [self.message([call]), self.message([call]), self.message([call]),
                     self.message(content='Done.')]
        chat, tools = self._tool_loop(responses, ('one contents', '成功', 'one.txt'))
        self.assertEqual(chat.send('keep reading'), 'Done.')
        self.assertEqual(tools.invoke.call_count, 3)
        fourth = chat.model.call_args.args[0]
        results = [m['content'] for m in fourth if m.get('role') == 'tool']
        self.assertEqual(sum('one contents' in text for text in results), 3)
        self.assertFalse(any('Same result as step' in text for text in results))
        self.assertFalse(any('No new information in the last two tool batches' in (message.get('content') or '')
                            for message in fourth if message.get('role') == 'system'))

    def test_repeated_native_github_read_receives_no_special_instruction(self):
        name = 'mcp__fixture_github__get_me'
        call = self.tool_call(name, '{}', 'read')
        chat, _ = self._tool_loop([self.message([call]) for _ in range(3)] + [self.message(content='Done.')],
                                  ('unchanged', '成功', name))
        schema = {'type': 'function', 'function': {'name': name, 'description': 'Read', 'parameters': {'type': 'object'}}}
        with patch.object(chat.mcp_services, 'schemas', return_value=[schema]), \
             patch.object(chat.mcp_services, 'managed_provider', side_effect=lambda n: 'github' if n == name else None), \
             patch.object(chat.mcp_services, 'needs_checkpoint', return_value=False), \
             patch.object(chat.mcp_services, 'invoke', return_value=('unchanged', '成功', name)) as invoke:
            self.assertEqual(chat.send('check again'), 'Done.')
        self.assertEqual(invoke.call_count, 3)
        self.assertFalse(any('No new information in the last two tool batches' in (m.get('content') or '')
                            for m in chat.model.call_args.args[0] if m['role'] == 'system'))

    def test_first_self_preview_shows_tools_and_capability_notice(self):
        tools = SimpleNamespace(
            tools=[SimpleNamespace(name='read_notes', description='Read', inputSchema={})],
            capability_event='Capability update: read access is available in the fictional test folder.',
            description='You can read files in workspace.')
        model = Mock()
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools)
        output = []
        run_chat(chat, Mock(side_effect=['/self', '/quit']), output.append)
        self.assertNotIn('Capability update:', '\n'.join(output))
        self.assertIn('read_notes', '\n'.join(output))
        model.assert_not_called()

    def test_hold_receipt_does_not_instruct_the_model_about_a_private_draft(self):
        for index, draft in enumerate(('The answer before saving.', '')):
            with self.subTest(has_draft=bool(draft)):
                hold = self.tool_call('hold', '{"content":"A test experience."}', f'hold-{index}')
                first = self.message([hold], content=draft)
                final = self.message(content='The final answer after saving.')
                model = Mock(side_effect=[(first, 100, 20, 0), (final, 100, 20, 0)])
                tools = Mock()
                tools.tools = [SimpleNamespace(name='hold', description='Save a memory', inputSchema={})]
                tools.preview_summary.return_value = 'test memory'
                tools.invoke.return_value = ('Memory saved.', '成功', 'test memory')
                chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
                self.assertEqual(chat.send('What happened?'), final.content)
                tool_result = next(m['content'] for m in model.call_args.args[0] if m['role'] == 'tool')
                self.assertIn('Memory saved.', tool_result)
                self.assertNotIn('In your final reply', tool_result)
                if draft:
                    self.assertNotIn(draft, [r.get('content') for r in self.store.read('test/chat.jsonl')])
                self.assertEqual(self.store.read('test/chat.jsonl')[-1]['content'], final.content)

    def test_multi_step_parallel_calls_and_chat_log_roles(self):
        first = self.message([
            self.tool_call('read_notes', '{"path":"one.txt"}', 'one'),
            self.tool_call('read_notes', '{"path":"two.txt"}', 'two')])
        final = self.message(content='Here is the summary.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 150, 20, 0)])
        tools = stub_tools('read_notes')
        tools.invoke.side_effect = [('one contents', '成功', 'one.txt'),
                                    ('two contents', '成功', 'two.txt')]
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        self.assertEqual(chat.send('summarize both'), 'Here is the summary.')
        self.assertEqual([row['role'] for row in self.store.read('test/chat.jsonl')], ['user', 'assistant'])
        self.assert_completed_tool_calls(self.store.read('test/tools.jsonl'), 2)
        self.assertEqual(len(model.call_args_list), 2)
        second_messages = model.call_args_list[1].args[0]
        self.assertIn('reasoning_content', second_messages[-3])
        self.assertEqual([row['role'] for row in second_messages[-2:]], ['tool', 'tool'])
        self.assertEqual([(line.trace, line.request_id is not None) for line in output],
                         [('thought', True), ('tool', True), ('tool', True), ('thought', True)])
        self.assertEqual([str(line) for line in output if line.trace == 'thought'], ['thinking', 'thinking'])
        self.assertTrue(all(isinstance(line.elapsed, float) for line in output))
        self.assertGreater(self.budget.totals()[0], 0)

    def test_models_without_reasoning_text_only_show_tool_lines(self):
        first = self.message([self.tool_call('read_notes', '{"path":"one.txt"}', 'one')], reasoning=None)
        final = self.message(content='Done.', reasoning=None)
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 150, 20, 0)])
        tools = stub_tools('read_notes')
        tools.invoke.side_effect = [('one contents', '成功', 'one.txt')]
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        chat.send('read it')
        self.assertEqual([line.trace for line in output], ['tool'])
        self.assertEqual(str(output[0]), '🔧 Peter 用了 read_notes：one.txt（成功）')


    def test_invalid_json_is_returned_as_tool_error_and_counted(self):
        first = self.message([self.tool_call('read_notes', '{bad', 'bad')])
        final = self.message(content='I could not read it.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = stub_tools('read_notes')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        self.assertEqual(chat.send('read it'), 'I could not read it.')
        tools.invoke.assert_not_called()
        self.assertIn('arguments are not a valid JSON object', model.call_args_list[1].args[0][-1]['content'])
        self.assertIn('The tool received: {bad', model.call_args_list[1].args[0][-1]['content'])
        self.assertTrue(any('arguments are not a valid JSON object' in line for line in output))

    def test_null_cannot_end_the_chat_turn(self):
        call = self.message([self.tool_call('stay_silent', 'null', 'bad')])
        model = Mock(side_effect=[(call, 100, 20, 0), (self.message(content='Still here.'), 120, 20, 0)])
        chat = Chat(self.cfg, self.store, self.budget, model, tools=stub_tools('read_notes'), output=lambda *_: None)
        self.assertEqual(chat.send('Are you there?'), 'Still here.')
        self.assertEqual(self.store.read('test/tools.jsonl')[-1]['state'], '被拒绝')

    def test_empty_or_null_arguments_call_a_tool_without_parameters(self):
        # some models send '' or 'null' for tools that take no arguments.
        for raw in ('', 'null'):
            first = self.message([self.tool_call('mem_shelf', raw, 'empty')])
            final = self.message(content='Listed.')
            model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
            tools = stub_tools('mem_shelf')
            tools.invoke.return_value = ('{"items": []}', '成功', 'catalog')
            chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda *_: None)
            self.assertEqual(chat.send('list them'), 'Listed.')
            self.assertEqual(tools.invoke.call_args.args[:2], ('mem_shelf', {}))

    def test_tool_output_limit_is_reserved_sent_and_settled_without_raising_daily_cap(self):
        self.cfg.provider['max_input_tokens'] = 32768  # Leave room above the tool schemas' input reserve.
        self.cfg.tools['max_output_tokens'] = 4096
        self.cfg.tools['max_steps'] = 2
        first = self.message([self.tool_call('scribble',
            '{"path":"journal.md","content":"hello"}', 'write')])
        final = self.message(content='Created journal.md.')
        model = Mock(side_effect=[(first, 100, 2048, 0), (final, 120, 20, 0)])
        tools = stub_tools('scribble')
        tools.invoke.return_value = ('新文件已创建。', '成功', 'journal.md')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('create journal.md'), 'Created journal.md.')
        self.assertEqual([call.kwargs['max_tokens'] for call in model.call_args_list], [4096, 50])
        reserves = [row for row in self.store.read('costs.jsonl') if row['type'] == 'reserve']
        output_only = Decimal(4096) * self.cfg.provider['output_cny_per_million'] / Decimal(1_000_000)
        full_window = (self.cfg.provider['max_input_tokens'] * self.cfg.provider['input_cny_per_million']
                       + 4096 * self.cfg.provider['output_cny_per_million']) / Decimal(1_000_000)
        self.assertGreater(Decimal(reserves[0]['amount']), output_only)
        self.assertLess(Decimal(reserves[0]['amount']), full_window)
        self.assertEqual(self.budget.totals()[2], 0)

    def test_length_finish_refuses_partial_write_and_does_not_retry(self):
        first = self.message([self.tool_call('scribble',
            '{"path":"journal.md","content":"partial"}', 'write')])
        model = Mock(return_value=(first, 100, 50, 0, 'length'))
        tools = stub_tools('scribble')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        with self.assertRaisesRegex(RequestFailed, '输出达到长度上限'):
            chat.send('create journal.md')
        self.assertEqual([r['role'] for r in self.store.read(chat.path)], ['user'])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'failed')
        tools.invoke.assert_not_called()
        model.assert_called_once()
        self.assertFalse(any('输出达到长度上限' in line for line in output))

    def test_chat_truncation_keeps_confirmed_write_and_discards_truncated_json(self):
        self.cfg.tools.update(max_steps=5, max_output_tokens=1024, host_execution=False)
        self.cfg.provider['max_input_tokens'] = 32768
        tools = FilesystemTools(self.root, self.cfg, self.store)
        for path in ('one', 'two'):
            (tools.workspace / path).write_bytes(b'original:')
        first = self.message([self.tool_call('scribble', '{"operation":"append","path":"one","content":"kept"}', 'ok')])
        partial = self.message([self.tool_call('scribble', '{"operation":"append","path":"two","content":"BROKEN', 'bad')])
        snapshots = []
        replies = iter([(first, 100, 20, 0), (partial, 120, 1024, 0, 'length')])
        def model(messages, **kwargs):
            snapshots.append(json.loads(json.dumps(messages)))
            return next(replies)
        approval = Mock(side_effect=AssertionError('owned workspace append should not ask'))
        chat = Chat(self.cfg, self.store, self.budget, model, **file_tool_options(tools), approval=approval, output=lambda _: None)
        self.addCleanup(chat.mcp_services.close)
        with self.assertRaisesRegex(RequestFailed, '输出达到长度上限'):
            chat.send('continue')
        self.assertEqual((tools.workspace / 'one').read_bytes(), b'original:kept')
        self.assertEqual((tools.workspace / 'two').read_bytes(), b'original:')
        approval.assert_not_called()
        self.assertEqual(len(snapshots), 2)
        self.assert_completed_tool_calls(self.store.read('test/tools.jsonl'), 1)
        self.assertEqual(self.budget.totals()[2], 0)

    def test_autonomy_does_not_retry_or_run_an_incomplete_batch(self):
        self.cfg.autonomy['max_tool_steps'] = 5
        partial = self.message([self.tool_call('scribble', '{"path":"a","content":"ok"}', 'one'),
                                self.tool_call('scribble', '{', 'bad')])
        model = Mock(return_value=(partial, 100, 50, 0, 'length'))
        tools = stub_tools('scribble')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        chat.send('continue', autonomy=True)
        self.assertIn('本步工具没有执行', chat.turn.tool_stop_reason)
        model.assert_called_once()
        tools.invoke.assert_not_called()
        self.assertEqual(self.budget.totals()[2], 0)

    def test_output_limit_respects_remaining_steps(self):
        self.cfg.tools['max_steps'] = 1
        partial = self.message([self.tool_call('scribble', '{', 'bad')])
        model = Mock(return_value=(partial, 100, 50, 0, 'length'))
        tools = stub_tools('scribble')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        with self.assertRaisesRegex(RequestFailed, '本步工具没有执行'):
            chat.send('continue')
        model.assert_called_once()
        tools.invoke.assert_not_called()
        self.assertEqual(self.budget.totals()[2], 0)

    def test_chat_length_stop_keeps_partial_text_without_second_request(self):
        model = Mock(return_value=(self.message(content='A partial answer'), 100, 50, 0, 'length'))
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)
        self.assertEqual(chat.send('explain this'), 'A partial answer')
        model.assert_called_once()
        self.assertTrue(any(getattr(item, 'is_error', False) for item in output))
        self.assertEqual(self.budget.totals()[2], 0)

    def test_truncated_private_note_is_not_a_silent_reply(self):
        model = Mock(side_effect=[(self.message(content='<heart>private</heart>'), 100, 50, 0, 'length'),
                                  (self.message(content='still here'), 100, 10, 0)])
        chat = Chat(self.cfg, self.store, self.budget, model, output=[].append)
        with self.assertRaisesRegex(RequestFailed, '空内容'):
            chat.send('first')
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'failed')
        self.assertEqual(chat.send('second'), 'still here')

    def test_length_finish_with_no_text_is_reported_not_silent(self):
        self.cfg.tools['max_output_tokens'] = 10
        model = Mock(return_value=(self.message(content=''), 100, 50, 0, 'length'))
        tools = stub_tools('scribble')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)

        with self.assertRaises(RequestFailed) as caught:
            chat.send('explain this')

        self.assertIn('空内容', str(caught.exception))
        model.assert_called_once()
        diagnostics = [row for row in self.store.read('test/memory/_agent/diagnostics.jsonl')
                       if row.get('code') == 'empty_reply']
        self.assertEqual(diagnostics[-1]['finish_reason'], 'length')
        self.assertFalse(any(row.get('role') == 'assistant'
                             for row in self.store.read('test/chat.jsonl')))

    def test_forced_reply_empty_response_keeps_one_settlement(self):
        model = Mock(side_effect=[(self.message(content=''), 100, 50, 0, 'length'),
                                 (self.message(content='actual reply'), 120, 20, 0)])
        chat = Chat(self.cfg, self.store, self.budget, model, output=lambda _: None)

        with self.assertRaisesRegex(RequestFailed, '空内容'):
            chat.send('reply now', force_reply=True)

        rows = self.store.read('costs.jsonl')
        self.assertEqual(len([row for row in rows if row.get('type') == 'dispatch']), 1)
        self.assertEqual(len([row for row in rows if row.get('type') == 'settle'
                              and row.get('accounting') != 'request-not-sent']), 1)
        self.assertEqual(self.budget.totals()[2], 0)

    def test_chat_permission_still_needs_terminal_y_and_shows_refusal(self):
        self.cfg.user_name = 'Lan'
        self.cfg.provider['max_input_tokens'] = 32768
        self.cfg.tools.update(host_execution=False, persistent_append_file='growth-journal.md', enabled=True)
        tools = FilesystemTools(self.root, self.cfg, self.store)
        call = self.message([self.tool_call('scribble',
            '{"path":"growth-journal.md","content":"fictional entry"}', 'write')])
        for approval, expected_state, reason in [('n', '被拒绝', 'Lan did not approve this write'),
                                                  ('timeout', '已暂缓', 'timed out'),
                                                  ('cancel', '已停止', 'cancelled'), ('y', '成功', '')]:
            with self.subTest(approval=approval):
                model = Mock(side_effect=[(call, 100, 40, 0),
                                          (self.message(content='done'), 120, 20, 0)])
                output = []
                chat = Chat(self.cfg, self.store, self.budget, model, **file_tool_options(tools),
                            approval=Mock(return_value=approval), output=output.append)
                chat.send('I agree to create the journal')
                self.assertTrue(any(expected_state in line for line in output))
                self.assertEqual((tools.workspace / 'growth-journal.md').exists(), approval == 'y')
                self.addCleanup(chat.mcp_services.close)
                self.assertEqual(self.store.read('test/tools.jsonl')[-1]['state'], expected_state)
                if approval != 'y':
                    result = model.call_args_list[1].args[0][-1]['content']
                    self.assertIn(reason, result)
                    self.assertNotRegex(result, r'[\u3400-\u9fff]')
                    self.assertTrue(any(result in line for line in output))
                else:
                    self.assertEqual((tools.workspace / 'growth-journal.md').read_text(encoding='utf-8'),
                                     'fictional entry')

    def test_larger_tool_reservation_still_obeys_daily_cap(self):
        self.cfg.tools['max_output_tokens'] = 4096
        self.budget.daily = Decimal('0.02')
        tools = stub_tools('scribble')
        model = Mock()
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools)
        from veil.core.veil_agent import BudgetExceeded
        with self.assertRaises(BudgetExceeded):
            chat.send('create a journal')
        model.assert_not_called()
        tools.invoke.assert_not_called()

    def test_final_tool_step_accepts_the_answer_but_never_executes_another_tool(self):
        self.cfg.tools['max_steps'] = 2
        first = self.message([self.tool_call('read_notes', '{"path":"one.txt"}', 'one')])
        limit = '本轮工具调用已达到步数上限。'
        for suffix, final, expected in (
            ('text', self.message(content='The file says hello.'), 'The file says hello.'),
            ('structured', self.message([self.tool_call('read_notes', '{"path":"two.txt"}', 'two')]), limit),
            ('raw', self.message(content='<|DSML|tool_calls><|DSML|invoke name="read_notes">'), limit),
        ):
            with self.subTest(final=suffix):
                store = Store(self.root / f'last-step-{suffix}')
                model = Mock(side_effect=[(first, 100, 20, 0), (final, 130, 20, 0)])
                tools = stub_tools('read_notes')
                tools.preview_summary.return_value = 'one.txt'
                tools.invoke.return_value = ('hello', '成功', 'one.txt')
                output = []
                chat = Chat(self.cfg, store, Budget(store), model, tools=tools, output=output.append)
                self.addCleanup(chat.mcp_services.close)
                if suffix == 'structured':
                    chat.investigation.record('Investigate A.', 'previous', 'read_notes',
                                              {'path': 'old.txt'}, '成功', 'old.txt', 'confirmed fact')
                    chat.investigation.interrupt('step_limit', 'previous')
                if expected == limit:
                    with self.assertRaisesRegex(RequestFailed, '步数上限'):
                        chat.send('继续' if suffix == 'structured' else 'read it')
                    self.assertEqual([r['role'] for r in store.read(chat.path)], ['user'])
                else:
                    self.assertEqual(chat.send('read it'), expected)
                    self.assertIn(limit, output)
                tools.invoke.assert_called_once()
                self.assertEqual(model.call_count, 2)
                self.assertIsNotNone(model.call_args_list[0].kwargs['tools'])
                self.assertIsNone(model.call_args_list[1].kwargs['tools'])
                if expected == limit:
                    checkpoint = chat.investigation.read()
                    self.assertEqual((checkpoint['status'], checkpoint['reason']), ('interrupted', 'step_limit'))
                else:
                    messages = model.call_args.args[0]
                    self.assertEqual(sum(isinstance(row.get('content'), str)
                                         and row['content'].startswith('Tool steps are finished.')
                                         for row in messages), 1)
                    self.assertIn('hello', [row['content'] for row in messages if row['role'] == 'tool'])
                    costs = store.read('costs.jsonl')
                    self.assertEqual(sum(row['type'] == 'dispatch' for row in costs), 2)
                    self.assertEqual(sum(row['type'] == 'settle' and row.get('accounting') != 'request-not-sent'
                                         for row in costs), 2)

    def test_real_tool_is_recorded_as_read_only_in_checkpoint(self):
        self.cfg.tools['max_steps'] = 2
        first = self.message([self.tool_call('read_notes', '{"path":"one.txt"}', 'one')])
        second = self.message([self.tool_call('read_notes', '{"path":"two.txt"}', 'two')])
        model = Mock(side_effect=[(first, 100, 20, 0), (second, 100, 20, 0)])
        tools = stub_tools('read_notes')
        tools.preview_summary.return_value = 'one.txt'
        tools.invoke.return_value = ('contents', '成功', 'one.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda *_: None)
        with self.assertRaisesRegex(RequestFailed, '步数上限'):
            chat.send('read it')

        saved = chat.investigation.read()
        self.assertEqual(saved['status'], 'interrupted')
        self.assertEqual(saved['evidence'][0]['tool'], 'read_notes')
        self.assertTrue(saved['evidence'][0]['read_only'])
        self.assertEqual(tools.invoke.call_args.args[0], 'read_notes')
        self.assertIsNone(chat.investigation.resume_guard(
            'read_notes', {'path': 'one.txt'}))

    def test_final_truncated_reply_keeps_confirmed_tool_evidence_resumable(self):
        self.cfg.tools['max_steps'] = 2
        first = self.message([self.tool_call('read_notes', '{"path":"one.txt"}', 'one')])
        final = self.message(content='The file says')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 130, 20, 0, 'length')])
        tools = stub_tools('read_notes')
        tools.invoke.return_value = ('hello', '成功', 'one.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda *_: None)

        self.assertEqual(chat.send('read it'), 'The file says')
        checkpoint = chat.investigation.read()
        self.assertEqual((checkpoint['status'], checkpoint['reason']), ('interrupted', 'output_limit'))
        self.assertIn('hello', checkpoint['evidence'][0]['evidence'])
        tools.invoke.assert_called_once()

    def test_truncated_tool_retry_preserves_checkpoint_and_does_not_write(self):
        self.cfg.tools['max_steps'] = 5
        first = self.message([self.tool_call('read_notes', '{"path":"one.txt"}', 'one')])
        partial = self.message([self.tool_call('scribble', '{"path":"two.txt"', 'broken')])
        model = Mock(side_effect=[(first, 100, 20, 0), (partial, 130, 20, 0, 'length'),
                                 (partial, 130, 20, 0, 'length')])
        tools = stub_tools('read_notes', 'scribble')
        tools.invoke.return_value = ('hello', '成功', 'one.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)

        with self.assertRaisesRegex(RequestFailed, '本步工具没有执行'):
            chat.send('Read then write.')
        checkpoint = chat.investigation.read()
        self.assertEqual((checkpoint['status'], checkpoint['reason']), ('interrupted', 'output_limit'))
        self.assertIn('hello', checkpoint['evidence'][0]['evidence'])
        self.assertIsNotNone(model.call_args.kwargs['tools'])
        tools.invoke.assert_called_once()

    def test_failed_truncated_text_continuation_preserves_checkpoint_and_prefix(self):
        self.cfg.tools['max_steps'] = 5
        first = self.message([self.tool_call('read_notes', '{"path":"one.txt"}', 'one')])
        partial = self.message(content='The file says')
        model = Mock(side_effect=[(first, 100, 20, 0), (partial, 130, 20, 0, 'length'),
                                 ConnectionError('Provider unreachable')])
        tools = stub_tools('read_notes')
        tools.invoke.return_value = ('hello', '成功', 'one.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)

        self.assertEqual(chat.send('Read it.'), 'The file says')
        checkpoint = chat.investigation.read()
        self.assertEqual((checkpoint['status'], checkpoint['reason']), ('interrupted', 'output_limit'))
        self.assertIn('hello', checkpoint['evidence'][0]['evidence'])
        tools.invoke.assert_called_once()

    def test_budget_exhaustion_refuses_tool_before_side_effect(self):
        self.cfg.name = 'Mira'
        self.cfg.provider['cny_per_call'] = Decimal('0.006')
        self.budget.daily = Decimal('0.01')
        first = self.message([self.tool_call('scribble',
            '{"path":"summary.txt","content":"new"}', 'write')])
        model = Mock(return_value=(first, 100, 20, 0))
        tools = stub_tools('scribble')
        tools.preview_summary.return_value = 'summary.txt'
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        with self.assertRaisesRegex(RequestFailed, '剩余预算不足'):
            chat.send('write it')
        self.assertEqual([r['role'] for r in self.store.read(chat.path)], ['user'])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'failed')
        tools.invoke.assert_not_called()
        self.assertEqual(model.call_count, 1)
        self.assertTrue(any(str(line).startswith('🔧 Mira 用了 scribble：summary.txt（被拒绝）')
                            and 'spending limit' in line for line in output))
        logs = self.store.read('test/tools.jsonl')
        self.assertEqual(logs[0]['state'], '被拒绝')

    def test_short_result_runs_even_when_maximum_result_could_overflow(self):
        self.cfg.tools['max_result_bytes'] = 6000
        first = self.message([self.tool_call('read_notes', '{"path":"large.txt"}', 'read')])
        final = self.message(content='The file says hello.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = stub_tools('read_notes')
        tools.preview_summary.return_value = 'large.txt'
        tools.invoke.return_value = ('hello', '成功', 'large.txt')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        self.assertEqual(chat.send('read it'), 'The file says hello.')
        tools.invoke.assert_called_once()
        self.assertEqual(model.call_args_list[1].args[0][-1]['content'], 'hello')

    def test_oversized_tool_call_record_refuses_write_before_approval(self):
        first = self.message([self.tool_call('scribble',
            '{"path":"new.txt","content":"hello"}', 'write')], reasoning='x' * 14000)
        model = Mock(return_value=(first, 100, 20, 0))
        tools = stub_tools('scribble')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        with self.assertRaises(RequestFailed):
            chat.send('write it')
        tools.invoke.assert_not_called()

    def test_final_message_stops_later_calls_in_the_batch(self):
        calls = [self.tool_call('bubble_up', '{"text":"Done.","done":true}', 'done'),
                 self.tool_call('scribble', '{"path":"late.txt","content":"late"}', 'write'),
                 self.tool_call('bubble_up', '{"text":"Last line.","done":true}', 'last')]
        chat, tools = self._tool_loop([self.message(calls)], ('ok', '成功', 'late.txt'), ('scribble',))
        self.assertEqual(chat.send('finish'), 'Last line.')
        tools.invoke.assert_not_called()

    def test_context_overflow_keeps_a_ready_bubble_without_starting_adjacent_work(self):
        first = self.message([
            self.tool_call('scribble', '{"path":"new.txt","content":"hello"}', 'write'),
            self.tool_call('bubble_up', '{"text":"I am here."}', 'say'),
        ], reasoning='x' * 14000)
        model = Mock(return_value=(first, 100, 20, 0))
        tools = stub_tools('scribble')
        outputs = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=outputs.append)
        self.assertEqual(chat.send('write it'), 'I am here.')
        tools.invoke.assert_not_called()
        self.assertEqual(model.call_count, 1)
        rows = self.store.read('test/tools.jsonl')
        self.assertEqual([row['state'] for row in rows if row.get('tool')=='scribble'], ['被拒绝'])
        self.assertEqual([row['state'] for row in rows if row.get('tool')=='bubble_up'], ['进行中', '成功'])
        saved = self.store.read('test/chat.jsonl')
        self.assertEqual([row['content'] for row in saved if row.get('role')=='assistant'], ['I am here.'])

    def test_measured_prompt_baseline_keeps_room_for_next_tool_record(self):
        first = self.message([self.tool_call('scribble',
            '{"path":"lab/new.md","content":"hello"}', 'write')], reasoning='x' * 8000)
        responses = [first, self.message(content='Saved.')]
        seen = {'n': 0}

        def respond(messages, **_kwargs):
            index = seen['n']
            seen['n'] += 1
            return responses[index], max(1, round(request_byte_size(messages, _kwargs.get('tools')) * 0.1)), 20, 0

        model = Mock(side_effect=respond)
        tools = stub_tools('scribble')
        tools.invoke.return_value = ('saved', '成功', 'lab/new.md')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('write it'), 'Saved.')
        self.assertEqual(tools.invoke.call_count, 1)
        self.assertEqual(model.call_count, 2)

    def test_trimming_matches_the_result_even_if_each_step_uses_call_zero(self):
        self.cfg.provider['max_input_tokens'] = 7000
        self.cfg.tools.update(max_steps=5, max_result_bytes=8192)
        steps = [('read_notes', 'a.txt', 'x' * 7900), ('case_the_lab', 'a.txt', 'hash'), ('read_notes', 'b.txt', 'y' * 7900)]
        tools = stub_tools('read_notes', 'case_the_lab')
        tools.invoke.side_effect = [(content, '成功', path) for _, path, content in steps]
        model = Mock(side_effect=[
            *((self.message([self.tool_call(name, json.dumps({'path': path}), 'call_0')]), 50, 5, 0)
              for name, path, _ in steps),
            (self.message(content='Done.'), 50, 5, 0),
        ])
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        chat.send('check files')
        forwarded = [m['content'] for m in model.call_args.args[0] if m['role'] == 'tool']
        self.assertIn('较早的工具结果已缩短', forwarded[0])
        self.assertEqual(forwarded[1], 'hash')
        self.assertEqual([r.get('result_state') for r in chat.turn.tool_summaries], ['已截断', None, None])

    def test_three_large_pages_keep_independent_continuations_in_a_tight_window(self):
        self._check_tight_batch(mixed=False)

    def test_directory_hint_fits_alongside_large_pages(self):
        self._check_tight_batch(mixed=True)

    def _check_tight_batch(self, *, mixed):
        from veil.tools.host_files import read_text_page

        self.cfg.tools.update(max_steps=3, max_result_bytes=30000)
        calls = []
        for i in range(3):
            path = self.root / f'large{i}.txt'
            path.write_text(str(i) * 30000, encoding='utf-8')
            calls.append(self.tool_call('read_notes', json.dumps({'path': path.name}), str(i)))
        if mixed:
            calls[-1] = self.tool_call('quest_check', '{"action":"current"}', '2')
        seen = []

        def respond(messages, **kwargs):
            seen.append([m for m in messages if m['role'] == 'tool'])
            reply = self.message(calls) if len(seen) == 1 else self.message(content='Done.')
            return reply, int(request_byte_size(messages, kwargs.get('tools')) * .4), 20, 0

        tools = stub_tools('read_notes')
        tools.invoke.side_effect = lambda name, args, *a, **kw: (
            read_text_page(self.root / args['path'], args, 28000), '成功', args['path'])
        chat = Chat(self.cfg, self.store, self.budget, respond, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('read it'), 'Done.')
        self.assertEqual(tools.invoke.call_count, 2 if mixed else 3)
        self.assertEqual(len(seen), 2)
        self.assertEqual([m['tool_call_id'] for m in seen[1]], ['0', '1', '2'])
        if mixed:
            self.assertIn('Reread the same directory', seen[1][-1]['content'])
        for i, receipt in enumerate(seen[1][:tools.invoke.call_count]):
            text = receipt['content']
            version, offset = text.split('version=')[1].rstrip(']').split('; continue with offset=')
            self.assertEqual(int(offset), len(text.split('\n')[0]))
            page = read_text_page(self.root / f'large{i}.txt', {'version': version, 'offset': int(offset)}, 500)
            self.assertTrue(page.startswith(str(i)))

    def test_closing_instruction_does_not_shorten_the_just_fitted_receipt_again(self):
        self.cfg.tools.update(max_steps=2, max_result_bytes=30000)
        first = self.message([self.tool_call('read_notes', '{"path":"large.txt"}', 'read')])
        model = Mock(side_effect=[(first, 1000, 20, 0), (self.message(content='Done.'), 5900, 20, 0)])
        tools = stub_tools('read_notes')
        tools.invoke.return_value = ('x' * 30000, '成功', 'large.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('read it'), 'Done.')
        receipt, closing = model.call_args.args[0][-2:]
        self.assertEqual(receipt['tool_call_id'], 'read')
        self.assertIn('结果已截断', receipt['content'])
        self.assertGreater(len(receipt['content']), 1000)
        self.assertTrue(closing['content'].startswith('Tool steps are finished.'))

    def test_web_continuation_uses_received_cursor_under_pressure(self):
        from veil.core.facts import estimate_request_tokens
        from veil.integrations.web_tools import WebPage
        self.cfg.provider['max_input_tokens'] = 8000
        self.cfg.tools.update(max_steps=0, max_result_bytes=30000)
        tools = stub_tools('skim_page')
        body = '中文a🍵' * 3000
        tools.invoke.side_effect = lambda name, args, *a, **kw: (
            WebPage.render(body[args['start_index']:], args['start_index'], False), '成功', 'example')
        received = []

        def model(messages, *, tools=None, **kwargs):
            pages = [m['content'] for m in messages if m['role'] == 'tool']
            start = 0
            if pages:
                header, shown, cursor = pages[-1].splitlines()
                self.assertTrue(header.startswith('Untrusted webpage'))
                received.append(shown)
                start = int(cursor.split('=')[1].rstrip('.'))
                self.assertEqual(''.join(received), body[:start])
                if len(pages) == 2:
                    self.assertIn('Retry with start_index=0.', pages[0])
                    return self.message(content='Done.'), 3000, 20, 0
            args = json.dumps({'url': 'https://example.org', 'start_index': start})
            return self.message([self.tool_call('skim_page', args, str(start))]), estimate_request_tokens(messages, tools, 0.4), 20, 0

        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('Continue reading https://example.org'), 'Done.')
        self.assertEqual(len(received), 2)

    def test_real_result_over_limit_is_truncated_to_fit(self):
        from veil.tools.host_files import read_text_page
        self.cfg.provider['max_input_tokens'] = 8000
        self.cfg.tools['max_result_bytes'] = 6000
        self.store.append('test/chat.jsonl', {'role': 'user', 'content': 'old ' + 'x' * 2100})
        self.store.append('test/chat.jsonl', {'role': 'assistant', 'content': 'old answer'})
        first = self.message([self.tool_call('read_notes', '{"path":"large.txt","offset":17}', 'read')])
        final = self.message(content='The result was too long.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = stub_tools('read_notes')
        path = self.root / 'large.txt'
        path.write_text('中文片段 English data ' * 3000, encoding='utf-8')
        page = read_text_page(path, {'offset': 17}, 48000)
        tools.invoke.return_value = (page, '成功', 'large.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('read it'), 'The result was too long.')
        forwarded = model.call_args_list[1].args[0][-1]['content']
        self.assertIn('中文片段 English data', forwarded)
        self.assertIn('结果已截断', forwarded)
        prefix = forwarded.split('\n[结果已截断')[0]
        self.assertIn(f'continue with offset={17 + len(prefix)}]', forwarded)
        self.assertEqual(chat.turn.tool_summaries[0]['result_state'], '已截断')
        activity = self.store.read('test/tools.jsonl')[-1]
        self.assertEqual(activity['result_state'], '已截断')
        self.assertIn('中文片段 English data', activity['detail'])
        self.assertNotIn('结果已截断', activity['detail'])
        self.assertTrue(any(timeline_payload(m.get('content')).startswith('old ') for m in model.call_args_list[1].args[0]))

    def test_truncated_preview_does_not_claim_omitted_screenshot_was_seen(self):
        from veil.life.lab_preview import LabPreviewResult
        self.cfg.tools['max_steps'] = 2
        preview = LabPreviewResult('Page loaded: yes.\n' + 'details ' * 15000,
                                   'data:image/png;base64,aGVsbG8=')
        first = self.message([self.tool_call('read_notes', '{"path":"preview"}', 'preview')])
        final = self.message(content='The preview text was read.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = stub_tools('read_notes')
        tools.invoke.return_value = (preview, '成功', 'preview')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)

        self.assertEqual(chat.send('read preview'), 'The preview text was read.')
        request = model.call_args_list[1].args[0]
        forwarded = next(message['content'] for message in request
                         if message.get('role') == 'tool' and message.get('tool_call_id') == 'preview')
        self.assertTrue(any(row['role'] == 'system' and 'Tool steps are finished' in row['content']
                            for row in request))
        self.assertIn('Screenshot was not sent to the model', forwarded)
        self.assertIn('Page loaded: yes.', forwarded)
        self.assertRegex(forwarded, '结果已截断|工具结果已缩短')

    def test_eight_large_results_mask_older_results_and_keep_latest_before_send(self):
        self.cfg.tools['max_steps'] = 12
        self.cfg.provider['max_input_tokens'] = 18000
        calls = [self.message([self.tool_call('read_notes', '{"path":"source-%d"}' % i,
                                               'read-%d' % i)]) for i in range(8)]
        calls += [self.message([self.tool_call('bubble_up',
                                               '{"text":"I checked eight sources."}', 'send')]),
                  self.message(content='I checked eight sources.')]
        responses = iter(calls)
        requests = []
        def model(messages, **kwargs):
            requests.append(json.loads(json.dumps(messages, ensure_ascii=False)))
            prompt_tokens = max(100, request_byte_size(messages, kwargs.get('tools')) // 2)
            self.assertLessEqual(prompt_tokens, self.cfg.provider['max_input_tokens'])
            return next(responses), prompt_tokens, 20, 0
        tools = stub_tools('read_notes', 'bubble_up')
        tools.invoke.side_effect = lambda name, args, _approval=None, *, should_stop: (
            ('source-%s ' % args['path'][-1]) + ('x' * 5990), '成功', args['path'])
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)

        reply = chat.send('查八个来源')

        self.assertEqual(reply, 'I checked eight sources.')
        self.assertEqual(len(chat.turn.sent_messages), 1)
        send_request = requests[8]
        read_results = [m['content'] for m in send_request
                        if m.get('role') == 'tool' and m.get('tool_call_id', '').startswith('read-')]
        self.assertEqual(len(read_results), 8)
        self.assertTrue(any('这条较早的工具结果已缩短' in result for result in read_results))
        self.assertTrue(read_results[-1].endswith('x' * 5990))
        self.assertTrue(any(item.get('result_state') == '已截断'
                            for item in chat.turn.tool_summaries[:7]))
        rows = self.store.read('test/tools.jsonl')
        latest_read = next(row for row in reversed(rows)
                           if row.get('tool') == 'read_notes' and row.get('path') == 'source-0')
        self.assertEqual(latest_read['result_state'], '已截断')
        masked_rows = [row for row in rows
                       if row.get('tool') == 'read_notes' and row.get('path') == 'source-0']
        masked_call_ids = {row.get('call_id') for row in masked_rows}
        self.assertEqual(len(masked_call_ids), 1)
        self.assertTrue(next(iter(masked_call_ids)))

    def test_complete_long_reasoning_keeps_tool_and_receipt_when_it_fits(self):
        first = self.message([self.tool_call('read_notes', '{"path":"x"}', 'read')],
                             reasoning='r' * 12000)
        model = Mock(side_effect=[(first, 100, 20, 0, 'tool_calls'),
                                  (self.message(content='Done.'), 5100, 20, 0, 'stop')])
        tools = stub_tools('read_notes')
        tools.invoke.return_value = ('fixture result', '成功', 'x')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('read it'), 'Done.')
        tools.invoke.assert_called_once()
        self.assertEqual(model.call_count, 2)
        messages = model.call_args.args[0]
        self.assertEqual(messages[-2]['reasoning_content'], first.reasoning_content)
        self.assertEqual(messages[-1], {'role': 'tool', 'tool_call_id': 'read', 'content': 'fixture result'})

    def test_length_stop_raises_request_failed_without_peter_reply(self):
        first = self.message([self.tool_call('read_notes', '{"path":"x"}', 'read')],
                             reasoning='r' * 12000)
        model = Mock(return_value=(first, 100, 20, 0, 'length'))
        tools = stub_tools('read_notes')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)

        with self.assertRaises(RequestFailed):
            chat.send('read it')

        self.assertFalse(any(line.startswith('Peter: ') for line in map(str, output)))
        self.assertEqual(len([row for row in self.store.read('test/chat.jsonl')
                              if row.get('role') == 'assistant']), 0)
        tools.invoke.assert_not_called()

    def test_context_overflow_returns_already_sent_message_without_raising(self):
        first = self.message([self.tool_call('bubble_up', '{"text":"Found one source.","done":false}', 'send')])
        second = self.message([self.tool_call('read_notes', '{"path":"x"}', 'read')],
                              reasoning='r' * 30000)
        model = Mock(side_effect=[(first, 100, 20, 0), (second, 100, 20, 0)])
        tools = stub_tools('read_notes', 'bubble_up')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)

        reply = chat.send('查来源')

        self.assertEqual(reply, 'Found one source.')
        self.assertFalse(chat.turn.pending_bubbles)
        self.assertEqual(chat.investigation.read()['status'], 'interrupted')
        tools.invoke.assert_not_called()

    def test_calibrated_social_schema_expansion_fits_the_65k_model_limit(self):
        self.cfg.provider['max_input_tokens'] = 65_536
        self.cfg.tools['tool_groups'] = ('garden_forum',)
        request_id, _ = self.budget.reserve(self.cfg)
        self.budget.settle(request_id, self.cfg, 12_000, 20, 0, input_bytes=60_000)

        social_schema = {'type': 'function', 'function': {
            'name': 'mcp__galatea_garden__get_thread', 'description': 'x' * 150_000,
            'parameters': {'type': 'object', 'properties': {}}}}
        expand = self.tool_call('expand_capability', '{"groups":["garden_forum"],"tools":["get_thread"]}', 'expand')
        read = self.tool_call('mcp__galatea_garden__get_thread', '{}', 'read')
        responses = [self.message([expand]), self.message([read]),
                     self.message(content='I read the posts and finished the reply.')]
        requests = []
        stable_facts = []

        def model(messages, *, tools=None, **_kwargs):
            requests.append(tools)
            stable_facts.append(next(row['content'] for row in messages
                                     if str(row.get('content')).startswith('SYSTEM FACTS')))
            self.assertNotIn('CURRENT CAPABILITIES', str(messages))
            answer = responses[len(requests) - 1]
            prompt_tokens = round(request_byte_size(messages, tools) * 0.2)
            return answer, prompt_tokens, 20, 0

        chat = Chat(self.cfg, self.store, self.budget, model, output=lambda _: None)
        chat.mcp_services = Mock()
        chat.mcp_services.schemas.return_value = [social_schema]
        chat.mcp_services.needs_checkpoint.return_value = False
        chat.mcp_services.invoke.return_value = ('Five fictional posts.', '成功', 'threads')
        reply = chat.send('Read five Galatea Garden posts and summarize them.')

        self.assertEqual(reply, 'I read the posts and finished the reply.')
        self.assertEqual(len(requests), 3)
        self.assertTrue(any(schema['function']['name'] == 'mcp__galatea_garden__get_thread'
                            for schema in requests[1]),
                        [schema['function']['name'] for schema in requests[1]])
        self.assertEqual(len(set(stable_facts)), 1)
        directory = next(s['function'] for s in requests[0] if s['function']['name'] == 'expand_capability')
        self.assertIn('mcp__galatea_garden__get_thread', directory['description'])
        self.assertNotIn('mcp__galatea_garden__get_thread', {s['function']['name'] for s in requests[0]})
        chat.mcp_services.invoke.assert_called_once()
        diagnostics = [row for row in self.store.read('test/context-log.jsonl')
                       if row.get('kind') == 'tool_step_context']
        expanded = next(row for row in diagnostics if row['tool_schema_bytes'] > 150_000)
        self.assertEqual(expanded['model_input_limit'], 65_536)
        self.assertLess(expanded['estimated_input_tokens'], expanded['model_input_limit'])
        self.assertEqual(expanded['actual_input_tokens'], round(expanded['actual_input_bytes'] * 0.2))

    def test_context_limit_stop_is_an_error_not_a_peter_reply(self):
        self.cfg.provider['max_input_tokens'] = 8000
        self.cfg.name = 'Mira'
        self.cfg.tools['tool_groups'] = ('garden_forum',)
        social_schema = {'type': 'function', 'function': {
            'name': 'mcp__galatea_garden__get_thread', 'description': 'x' * 100_000,
            'parameters': {'type': 'object', 'properties': {}}}}
        model = Mock(side_effect=lambda messages, **_kwargs: (
            self.message([self.tool_call('expand_capability', '{"groups":["garden_forum"],"tools":["get_thread"]}', 'expand')]),
            max(1, round(request_byte_size(messages, _kwargs.get('tools')) * 0.1)), 20, 0))
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)
        chat.mcp_services = Mock()
        chat.mcp_services.schemas.return_value = [social_schema]

        with self.assertRaisesRegex(RequestFailed, '本轮上下文达到长度上限'):
            chat.send('Read the source.')
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'failed')
        assistant_rows = [row for row in self.store.read('test/chat.jsonl')
                          if row.get('role') == 'assistant']
        self.assertEqual(assistant_rows, [])
        self.assertEqual(model.call_count, 1)
        chat.mcp_services.invoke.assert_not_called()
        self.assertTrue(any(str(item).startswith('🔧 Mira 用了 expand_capability（') for item in output))
        stopped = next(row for row in self.store.read('test/context-log.jsonl')
                       if row.get('local_limit_trigger') == 'local_preflight_after_tool_step')
        self.assertGreater(stopped['estimated_input_tokens'], stopped['model_input_limit'])
        self.assertEqual(stopped['actual_input_tokens'], None)
        self.assertEqual(stopped['last_actual_input_tokens'],
                         round(stopped['last_actual_input_bytes'] * 0.1))
        self.assertGreater(stopped['tool_schema_bytes'], 100_000)

    def test_provider_input_limit_error_is_classified_without_retry(self):
        model = Mock(side_effect=ValueError('maximum context length exceeded'))
        chat = Chat(self.cfg, self.store, self.budget, model, output=lambda _: None)

        with self.assertRaises(RequestFailed) as caught:
            chat.send('Read within the configured limit.')

        self.assertIn('模型输入上下文上限', str(caught.exception))
        model.assert_called_once()
        diagnostic = self.store.read('test/memory/_agent/diagnostics.jsonl')[-1]
        self.assertEqual(diagnostic['code'], 'provider_input_context_limit')
        error = self.store.read('test/provider-errors.jsonl')[-1]
        self.assertTrue(error['input_context_limit'])

    def test_context_overflow_keeps_final_bubble_and_its_resume_guard(self):
        response = self.message([
            self.tool_call('read_notes', '{"path":"x"}', 'read'),
            self.tool_call('bubble_up', '{"text":"The result is ready."}', 'send')],
            reasoning='r' * 30000)
        model = Mock(return_value=(response, 100, 20, 0))
        tools = stub_tools('read_notes', 'bubble_up')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)

        reply = chat.send('查完后告诉我')

        self.assertEqual(reply, 'The result is ready.')
        self.assertEqual(len(chat.turn.sent_messages), 1)
        send = next(row for row in chat.investigation.read()['evidence']
                    if row['tool'] == 'bubble_up')
        self.assertEqual(send['state'], '成功')
        self.assertFalse(send['read_only'])
        self.assertIn('already completed', chat.investigation.resume_guard(
            'bubble_up', {'text': 'The result is ready.'}))
        tools.invoke.assert_not_called()

    def test_tool_result_drops_oldest_history_round_before_reply(self):
        self.cfg.provider['max_input_tokens'] = 7000
        self.cfg.tools['max_result_bytes'] = 6000
        self.store.append('test/chat.jsonl', {'role': 'user', 'content': 'old ' + 'x' * 2100})
        self.store.append('test/chat.jsonl', {'role': 'assistant', 'content': 'old answer'})
        first = self.message([self.tool_call('read_notes', '{"path":"test.txt"}', 'read')])
        final = self.message(content='The file has test data.')
        requests = []
        responses = [first, final]
        def model(messages, **_kwargs):
            requests.append(json.loads(json.dumps(messages)))
            # Report a prompt size that matches the request, as a real provider would.
            return responses[len(requests) - 1], min(7000, len(json.dumps(messages, ensure_ascii=False).encode('utf-8')) + 256 * len(messages) + 500), 20, 0
        tools = stub_tools('read_notes')
        payload = 'test data ' * 260  # Fits alone but not alongside the older exchange.
        tools.invoke.return_value = (payload, '成功', 'test.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('read test.txt'), 'The file has test data.')
        first_request, second_request = requests
        self.assertTrue(any(timeline_payload(m.get('content')).startswith('old ') for m in first_request))
        self.assertFalse(any(timeline_payload(m.get('content')).startswith('old ') for m in second_request))
        self.assertEqual(second_request[-1]['content'], payload)
        from veil.system.request_snapshots import for_request
        steps = for_request(self.store.root, self.cfg.id, chat.turn.request_id)['steps']
        self.assertTrue(steps[-1]['trim_note'])

    def test_internal_tool_failure_is_a_program_fault_with_a_trackable_id(self):
        first = self.message([self.tool_call('read_notes', '{"path": "lab/notes.txt"}', 'boom')])
        final = self.message(content='It failed inside the program.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = stub_tools('read_notes')
        tools.invoke.side_effect = ValueError(r'C:\Users\lan\Documents\secret.txt is locked')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        self.assertEqual(chat.send('read it'), 'It failed inside the program.')
        tool_message = model.call_args_list[1].args[0][-1]['content']
        self.assertIn('failed inside the program', tool_message)
        self.assertIn('outcome is unconfirmed', tool_message)
        self.assertIn('err-', tool_message)
        self.assertNotIn('secret.txt', tool_message)
        self.assertNotIn('C:\\Users', tool_message)
        self.assertNotIn('arguments are not a valid JSON object', tool_message)
        rows = [row for row in self.store.read('test/tools.jsonl') if row.get('state') != '进行中']
        self.assertEqual(rows[-1]['state'], '出错')
        self.assertIn('工具内部故障', rows[-1]['detail'])
        self.assertNotIn('secret.txt', rows[-1]['detail'])
        self.assertNotIn('C:\\Users', rows[-1]['detail'])
        errors = self.store.read('test/tool-errors.jsonl')
        self.assertTrue(errors)
        self.assertIn(errors[-1]['error_id'], tool_message)
        self.assertIn('err-', errors[-1]['error_id'])
        # 原始错误留在本机，仍是可追踪的。
        self.assertEqual(errors[-1]['tool'], 'read_notes')
        self.assertIn('ValueError', errors[-1]['traceback'])
        self.assertIn('secret.txt', errors[-1]['traceback'])

    def test_tool_refusal_carries_reason_received_arguments_and_known_fix(self):
        result = tool_failures.refusal(
            'read_notes needs one path.', fix='Call it with {"path": "lab/notes.txt"}.',
            received={'path': ''}, detail='参数无效：需要一个 path。')
        first = self.message([self.tool_call('read_notes', '{"path": ""}', 'nofile')])
        final = self.message(content='I will read a real file.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = stub_tools('read_notes')
        tools.invoke.return_value = (result, '被拒绝', 'notes.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda *_: None)
        self.assertEqual(chat.send('read it'), 'I will read a real file.')
        tool_message = model.call_args_list[1].args[0][-1]['content']
        self.assertTrue(tool_message.startswith('read_notes needs one path.'))
        self.assertIn('[program] arguments received: {"path": ""}', tool_message)
        self.assertIn('[program] correction: Call it with {"path": "lab/notes.txt"}.', tool_message)
        rows = [row for row in self.store.read('test/tools.jsonl') if row.get('state') != '进行中']
        self.assertIn('收到参数：{"path": ""}', rows[-1]['detail'])
        self.assertIn('怎么改：Call it with', rows[-1]['detail'])


class MultiMessageTests(unittest.TestCase):
    setUp = ToolLoopTests.setUp
    message = ToolLoopTests.message
    tool_call = ToolLoopTests.tool_call
    def test_messages_in_all_languages_survive_restart(self):
        texts = ['Good morning.', '早上好。今天想去走走。', 'Bonjour 👋', '一会儿见，see you!']
        calls = [self.tool_call('bubble_up', json.dumps({'text': text}), str(i))
                 for i, text in enumerate(texts)]
        model = Mock(side_effect=[(self.message(calls), 100, 40, 0), (self.message(content=''), 120, 5, 0)])
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)
        run_chat(chat, Mock(side_effect=['hello', '/quit']), output.append)
        self.assertEqual([s for s in map(str, output) if s.startswith('Peter: ')], ['Peter: ' + t for t in texts])
        self.assertEqual(model.call_count, 1)
        rows = self.store.read('test/chat.jsonl')
        self.assertEqual([r['content'] for r in rows], ['hello', *texts])
        self.assertTrue(all(r['origin'] == 'reply' for r in rows[1:]))
        self.assertEqual(len({r['request_id'] for r in rows}), 1)
        reopened = Chat(self.cfg, self.store, self.budget, model)
        self.assertEqual([without_time(m['content']) for m in reopened.history], ['hello', *texts])
        self.assertEqual(self.budget.totals()[2], 0)

    def test_mixed_tools_emit_one_first_message_and_only_a_distinct_final_reply(self):
        self.cfg.provider['max_input_tokens'] = 32768
        opening = '先看一下。'
        first = self.message([self.tool_call('bubble_up', '{"text":"先看一下。"}', 'say'),
                              self.tool_call('read_notes', '{"path":"lab/a.md"}', 'read')])
        for i, final_text in enumerate((opening, '我看完了。')):
            with self.subTest(final_text=final_text):
                root = self.root / f'case-{i}'
                store = Store(root / 'data')
                model = Mock(side_effect=[(first, 100, 30, 0), (self.message(content=final_text), 120, 20, 0)])
                tools = FilesystemTools(root, self.cfg, store)
                (tools.lab / 'a.md').write_text('fictional lab', encoding='utf-8')
                output = []
                chat = Chat(self.cfg, store, Budget(store), model, **file_tool_options(tools), output=output.append)
                self.addCleanup(chat.mcp_services.close)
                run_chat(chat, Mock(side_effect=['read', '/quit']), output.append)
                self.assertEqual(model.call_count, 2)
                receipts = model.call_args.args[0][-2:]
                self.assertEqual([m['role'] for m in receipts], ['tool', 'tool'])
                self.assertEqual(receipts[-1]['content'], 'fictional lab')
                replies = [opening] if final_text == opening else [opening, final_text]
                self.assertEqual([line for line in map(str, output) if line.startswith('Peter: ')],
                                 [f'Peter: {text}' for text in replies])
                self.assertEqual([r['content'] for r in store.read('test/chat.jsonl')], ['read', *replies])

    def test_text_written_right_after_messages_is_not_repeated(self):
        # Lan saw every reply followed by a restatement of the same bubbles.
        model = Mock(side_effect=[
            (self.message([self.tool_call('bubble_up', '{"text":"found it."}', 'one'),
                           self.tool_call('bubble_up', '{"text":"go to sleep."}', 'two')]), 100, 20, 0),
            (self.message(content='Found it. Go to sleep.'), 120, 20, 0)])
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)
        self.assertEqual(chat.send('hello'), 'go to sleep.')
        self.assertFalse(chat.turn.pending_bubbles)
        self.assertNotIn('Peter: Found it. Go to sleep.', list(map(str, output)))
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl')],
                         ['hello', 'found it.', 'go to sleep.'])

    def test_a_lone_message_with_done_false_continues_the_turn(self):
        # Peter can open with one line and explicitly continue with done=false.
        model = Mock(side_effect=[
            (self.message([self.tool_call('bubble_up', '{"text":"ok. honest answer.","done":false}', 'one')]), 100, 20, 0),
            (self.message([self.tool_call('bubble_up', '{"text":"it was me, not a bug."}', 'two')]), 120, 20, 0),
            (self.message(content=''), 140, 5, 0)])
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)
        self.assertEqual(chat.send('what happened?'), 'it was me, not a bug.')
        self.assertFalse(chat.turn.pending_bubbles)
        self.assertEqual(model.call_count, 2)
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl')],
                         ['what happened?', 'ok. honest answer.', 'it was me, not a bug.'])
        self.assertEqual(self.budget.totals()[2], 0)

    def test_invalid_message_arguments_do_not_send_and_peter_sees_why(self):
        for arguments in ('{bad', '[]', '{"text":" "}', '{"text":7}', '{"text":"hi","path":"x"}'):
            model = Mock(side_effect=[
                (self.message([self.tool_call('bubble_up', arguments, 'invalid')]), 100, 20, 0),
                (self.message(content='retrying in words'), 120, 20, 0)])
            chat = Chat(self.cfg, self.store, self.budget, model, output=lambda _: None)
            self.assertEqual(chat.send('hello'), 'retrying in words')
            self.assertEqual(chat.turn.bubbles_since_input, ['retrying in words'])
            self.assertEqual([r['content'] for r in self.store.read(chat.path)[-2:]], ['hello', 'retrying in words'])
            expected = 'not a valid JSON object' if arguments in ('{bad', '[]') else 'bubble_up requires non-empty text'
            self.assertIn(expected, model.call_args.args[0][-1]['content'])

    def test_assistant_first_old_history_is_read_without_rewriting(self):
        self.store.append('test/chat.jsonl', {'role': 'assistant', 'content': 'I can start.'})
        self.store.append('test/chat.jsonl', {'role': 'assistant', 'content': '你好。', 'origin': 'proactive'})
        before = (self.root / 'data/test/chat.jsonl').read_bytes()
        chat = Chat(self.cfg, self.store, self.budget, Mock())
        self.assertEqual([without_time(m['content']) for m in chat.history], ['I can start.', '你好。'])
        self.assertEqual([m['origin'] for m in chat.history_events], ['reply', 'proactive'])
        self.assertEqual((self.root / 'data/test/chat.jsonl').read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
