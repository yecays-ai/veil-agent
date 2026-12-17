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

from tests.timeline_support import timeline_payload, without_time
from veil.tools import tool_failures
from veil.tools.tools_agent import (ALLOW, LAB_ONLY, OWN_WORK, FilesystemTools, checked_path,
                         permitted_tools, tool_policy)
from veil.chat.request_context import model_tool_result
from veil.chat.bubble_split import join_reply_continuation
from veil.autonomy.investigation_checkpoint import stable_hash
from veil.core.veil_agent import (Budget, Chat, RequestFailed, Store, load_character,
                        UserError, request_byte_size,
                        run_chat)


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
        item.tools = [SimpleNamespace(name=name) for name in ALLOW | {'move_file'} | OWN_WORK]
        item.host_ready = True
        return item

    def test_only_explicitly_allowed_tools_are_offered_to_model(self):
        server = [SimpleNamespace(name=name, description='desc', inputSchema={})
                  for name in sorted(ALLOW | {'move_file'} | LAB_ONLY | OWN_WORK | {'unknown'})]
        result = permitted_tools(server)
        names = {item['function']['name'] for item in result}
        self.assertEqual(names, ALLOW | LAB_ONLY | OWN_WORK)
        self.assertEqual(tool_policy('preview_lab_page'), 'lab')
        self.assertEqual(tool_policy('run_command'), 'allow')
        self.assertEqual(tool_policy('write_file'), 'allow')
        self.assertEqual(tool_policy('edit_file'), 'deny')
        self.assertEqual(tool_policy('delete_file'), 'deny')
        self.assertEqual(tool_policy('move_lab_file'), 'workspace')
        self.assertEqual(tool_policy('move_file'), 'deny')
        self.assertEqual(tool_policy('unknown'), 'deny')

    def test_one_read_tool_accepts_a_batch_and_reads_real_host_paths(self):
        manager = self.manager()
        manager.cfg.tools['max_result_bytes'] = 4096
        (self.workspace / 'one.txt').write_text('alpha', encoding='utf-8')
        outside = self.root / 'outside.txt'
        outside.write_text('beta', encoding='utf-8')
        from veil.tools.host_files import HOST_FILE_TOOLS
        schemas = permitted_tools([tool for tool in HOST_FILE_TOOLS if tool.name == 'read_text_file'])
        self.assertEqual([schema['function']['name'] for schema in schemas], ['read_text_file'])
        self.assertIn('paths', schemas[0]['function']['parameters']['properties'])
        args = {'paths': ['one.txt', str(outside)]}
        result, state, _ = manager.invoke('read_text_file', args)
        self.assertEqual(state, '成功')
        self.assertIn('alpha', result)
        self.assertIn('outside workspace', result)
        self.assertNotIn('beta', result)
        manager.host_execution_enabled = True
        result, state, _ = manager.invoke('read_text_file', args, owner_host_turn=True)
        self.assertEqual(state, '成功')
        self.assertIn('beta', result)
        self.assertEqual(args, {'paths': ['one.txt', str(outside)]})
        self.assertEqual(manager.invoke('read_text_file', {'path': 'one.txt', 'paths': ['one.txt']})[1], '被拒绝')

    def test_write_tool_appends_without_bypassing_the_journal_grant(self):
        files = self.journal_manager()
        journal = self.workspace / 'growth-journal.md'
        journal.write_text('original', encoding='utf-8')
        normal = self.workspace / 'normal.txt'
        normal.write_text('first', encoding='utf-8')
        no_prompt = Mock(side_effect=AssertionError('ordinary file must not ask'))
        self.assertEqual(files.invoke('write_file', {'path': 'normal.txt', 'content': ' second', 'operation': 'append'},
                                      no_prompt)[1], '成功')
        self.assertEqual(normal.read_text(encoding='utf-8'), 'first second')
        self.assertEqual(files.invoke('write_file', {'path': 'growth-journal.md', 'content': ' forbidden',
                                                     'operation': 'append'}, lambda _: 'n')[1], '被拒绝')
        self.assertEqual(journal.read_text(encoding='utf-8'), 'original')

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

    def test_ordinary_workspace_files_are_written_without_asking(self):
        manager = self.manager()
        no_prompt = Mock(side_effect=AssertionError('the workspace is Peter\'s own; no approval'))
        self.assertEqual(manager.invoke('write_file', {'path': 'summary.txt', 'content': 'one'}, no_prompt)[1], '成功')
        self.assertEqual(manager.invoke('write_file', {'path': 'summary.txt', 'content': 'two'}, no_prompt)[1], '成功')
        self.assertEqual((self.workspace / 'summary.txt').read_text(encoding='utf-8'), 'two')
        self.assertEqual(manager.invoke('write_file', {'operation': 'append', 'path': 'summary.txt', 'content': '!'}, no_prompt)[1], '成功')
        self.assertEqual((self.workspace / 'summary.txt').read_text(encoding='utf-8'), 'two!')

    def test_lab_write_reports_invalid_text_instead_of_invalid_path(self):
        manager = self.manager()
        result, state, _ = manager.invoke('write_file', {'path': 'note.txt', 'content': '\ud800'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('UTF-8', result)
        self.assertFalse((self.workspace / 'note.txt').exists())
        self.assertEqual(manager.invoke('write_file', {'path': 'note.txt', 'content': '重试'})[1], '成功')
        self.assertEqual((self.workspace / 'note.txt').read_text(encoding='utf-8'), '重试')

    def test_journal_write_requires_consent_and_never_overwrites(self):
        manager = self.journal_manager()
        asked = Mock(return_value='n')
        result, state, path = manager.invoke('write_file',
            {'path': 'growth-journal.md', 'content': 'fictional'}, asked)
        self.assertIn('Lan did not approve', result)
        self.assertEqual(state, '被拒绝')
        asked.assert_called_once()
        allowed = Mock(return_value='y')
        result, state, path = manager.invoke('write_file',
            {'path': 'growth-journal.md', 'content': 'fictional'}, allowed)
        self.assertEqual((result, state, path), ('The new file was created.', '成功', 'growth-journal.md'))
        self.assertEqual((self.workspace / 'growth-journal.md').read_text(encoding='utf-8'), 'fictional')
        (self.workspace / 'growth-journal.md').write_text('old', encoding='utf-8')
        manager.invoke('write_file', {'path': 'growth-journal.md', 'content': 'new'}, allowed)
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
        result, state, _ = restarted.invoke('write_file', {'operation': 'append', 'path': 'growth-journal.md', 'content': '\n## 2026-10-20\nsecond\n'}, no_prompt)
        self.assertEqual(state, '成功')
        self.assertEqual(target.read_bytes(), original + b'\n## 2026-10-20\nsecond\n')
        grant = json.loads(manager.grant_path.read_text(encoding='utf-8'))
        self.assertEqual((grant['ctime_ns'], grant['size']),
                         (target.stat().st_ctime_ns, target.stat().st_size))
        result, state, _ = restarted.invoke('write_file', {'operation': 'append', 'path': 'growth-journal.md', 'content': '\n## 2026-10-21\nthird\n'}, no_prompt)
        self.assertEqual(state, '成功', result)
        self.assertTrue(target.read_bytes().endswith(b'\n## 2026-10-21\nthird\n'))
        no_prompt.assert_not_called()

    def test_authorized_append_never_creates_or_renews_an_invalid_standing_grant(self):
        manager = self.journal_manager()
        manager.host_execution_enabled = True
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
                self.assertEqual(manager.invoke('write_file', args, no_prompt, owner_host_turn=True)[1], '成功')
                self.assertTrue(target.read_bytes().endswith(b'!'))
                after = manager.grant_path.read_bytes() if manager.grant_path.exists() else None
                self.assertEqual(after, before)
                self.assertEqual(manager.invoke('write_file', args, lambda _: 'n')[1], '被拒绝')
                self.assertFalse(target.read_bytes().endswith(b'!!'))
        no_prompt.assert_not_called()

    def test_confirmed_authorized_append_stays_successful_if_grant_refresh_fails(self):
        manager = self.journal_manager()
        manager.host_execution_enabled = True
        target = self.workspace / 'growth-journal.md'
        target.write_bytes(b'journal')
        self.seed_legacy_grant(manager, target)
        args = {'operation': 'append', 'path': target.name, 'content': '!'}
        with patch.object(manager, '_save_append_grant', side_effect=OSError('fixture grant persistence failed')):
            result, state, _ = manager.invoke('write_file', args, owner_host_turn=True)
        self.assertEqual(state, '成功')
        self.assertIn('Do not repeat', result)
        self.assertEqual(target.read_bytes(), b'journal!')

    def test_unconfirmed_authorized_append_does_not_refresh_legacy_grant(self):
        manager = self.journal_manager()
        manager.host_execution_enabled = True
        target = self.workspace / 'growth-journal.md'
        target.write_bytes(b'journal')
        self.seed_legacy_grant(manager, target)
        original_grant = manager.grant_path.read_bytes()
        args = {'operation': 'append', 'path': target.name, 'content': '!'}
        with patch('veil.tools.tools_agent.os.fsync', side_effect=OSError('fixture fsync failed')):
            self.assertEqual(manager.invoke('write_file', args, owner_host_turn=True)[1], '结果未知')
        self.assertEqual(manager.grant_path.read_bytes(), original_grant)

    def test_append_to_other_files_is_direct_and_grant_is_limited_to_the_journal(self):
        manager = self.journal_manager()
        other = self.workspace / 'other.md'
        other.write_text('old', encoding='utf-8')
        no_prompt = Mock(side_effect=AssertionError('no approval for the rest of the workspace'))
        result, state, _ = manager.invoke('write_file', {'operation': 'append', 'path': 'other.md', 'content': 'new'}, no_prompt)
        self.assertEqual(state, '成功')
        self.assertEqual(other.read_text(encoding='utf-8'), 'oldnew')
        self.assertFalse(manager.grant_path.exists())
        result, state, _ = manager.invoke('grant_append', {'path': 'other.md'}, lambda _: 'y')
        self.assertEqual(state, '被拒绝')
        self.assertFalse(manager.grant_path.exists())
        journal = self.workspace / 'growth-journal.md'
        journal.write_text('j', encoding='utf-8')
        result, state, _ = manager.invoke('write_file', {'operation': 'append', 'path': 'growth-journal.md', 'content': 'x'}, lambda _: 'n')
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
            result, state, _ = manager.invoke('write_file', {'operation': 'append', 'path': path, 'content': 'new'}, lambda _: 'y')
            self.assertEqual(state, '被拒绝')
        target.write_text('old', encoding='utf-8')
        self.seed_legacy_grant(manager, target)
        target.unlink()
        target.write_text('replacement', encoding='utf-8')
        result, state, _ = manager.invoke('write_file', {'operation': 'append', 'path': 'growth-journal.md', 'content': 'new'}, lambda _: 'n')
        self.assertEqual(state, '被拒绝')
        self.assertEqual(target.read_text(encoding='utf-8'), 'replacement')

    def test_journal_identity_is_case_insensitive_on_every_platform(self):
        manager = self.journal_manager()
        target = self.workspace / 'Growth-Journal.md'
        target.write_text('keep', encoding='utf-8')
        manager.cfg.tools['persistent_append_file'] = 'growth-journal.md'
        result, state, _ = manager.invoke('write_file', {'path': 'growth-journal.md', 'content': 'replace'})
        self.assertEqual(state, '被拒绝', result)
        self.assertEqual(target.read_text(encoding='utf-8'), 'keep')
        self.seed_legacy_grant(manager, target)
        result, state, _ = manager.invoke('write_file', {'operation': 'append', 'path': 'Growth-Journal.md', 'content': ' note'},
            Mock(side_effect=AssertionError('grant should cover this path')))
        self.assertEqual(state, '成功', result)
        self.assertEqual(target.read_text(encoding='utf-8'), 'keep note')

    def test_journal_tools_are_offered_when_filesystem_starts(self):
        store = Store(self.root / 'data')
        cfg = SimpleNamespace(id='test', user_name='Lan', tools={'enabled': True, 'host_execution': True,
            'folder': 'data/test/workspace', 'max_steps': 3,
            'max_result_bytes': 64, 'persistent_append_file': 'growth-journal.md'})
        manager = FilesystemTools(self.root, cfg, store)
        names = {tool.name for tool in manager.tools}
        self.assertLessEqual({'run_command', 'list_directory', 'read_text_file', 'write_file',
                              'move_lab_file', 'lab_file_digest',
                              'preview_lab_page'}, names)
        self.assertEqual({item['function']['name'] for item in permitted_tools(manager.tools)},
                         names)
        manager.attach_game_manager(object())
        self.assertIn('open_lab_game', {tool.name for tool in manager.tools})
        self.assertNotIn('grant_append', names)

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
            result, state, _ = manager.invoke('write_file', {'operation': 'append', 'path': 'growth-journal.md', 'content': 'new'}, lambda _: 'y')
        self.assertEqual(state, '被拒绝')
        self.assertEqual(target.read_text(encoding='utf-8'), 'replacement')

    def test_exclusive_write_refuses_a_file_created_during_approval(self):
        manager = self.journal_manager()
        target = self.workspace / 'growth-journal.md'
        def approve(_):
            target.write_text('racing content', encoding='utf-8')
            return 'y'
        result, state, _ = manager.invoke('write_file',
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
            result, state, _ = manager.invoke('write_file',
                {'path': 'growth-journal.md', 'content': 'new content'}, lambda _: 'y')
        self.assertEqual(state, '被拒绝')
        self.assertIn('target already exists', result)
        self.assertEqual(target.read_text(encoding='utf-8'), 'racing content')

    def test_denied_tools_are_refused_and_missing_paths_report_real_error(self):
        manager = self.manager()
        result, state, _ = manager.invoke('move_file', {'source': 'a.txt', 'destination': 'b.txt'})
        self.assertEqual(state, '被拒绝')
        result, state, _ = manager.invoke('read_text_file', {'path': 'missing.txt'})
        self.assertEqual(state, '出错')
        self.assertIn('File not found', result)

    def test_result_is_truncated_by_utf8_bytes(self):
        manager = self.manager()
        (self.workspace / 'a.txt').write_text('你' * 40, encoding='utf-8')
        result, state, _ = manager.invoke('read_text_file', {'path': 'a.txt'})
        self.assertIn('已截断，共 120 字节', result)
        self.assertLessEqual(len(result.split('\n')[0].encode('utf-8')), 64)
        self.assertEqual(state, '成功')

    def test_capability_manifest_is_versioned_and_relative(self):
        store = Store(self.root / 'data')
        manager = FilesystemTools.__new__(FilesystemTools)
        manager.cfg = SimpleNamespace(id='test')
        manager.store = store
        manager.folder_name = 'workspace'
        manager.cap_path = self.root / 'data' / 'test' / 'capabilities.json'
        manager._record_capabilities(['run_command', 'read_text_file', 'write_file'])
        manifest = json.loads(manager.cap_path.read_text(encoding='utf-8'))
        self.assertEqual(manifest['version'], 1)
        self.assertEqual(manifest['folder'], 'workspace')
        self.assertEqual(manifest['tools'], {'run_command': 'allow', 'read_text_file': 'allow', 'write_file': 'allow'})
        self.assertNotIn(str(self.root), json.dumps(manifest))
        self.assertIn('write_file (direct use)', FilesystemTools._description(manager, ['write_file']))
        reopened = FilesystemTools.__new__(FilesystemTools)
        reopened.cfg, reopened.store = manager.cfg, store
        reopened.folder_name, reopened.cap_path = manager.folder_name, manager.cap_path
        reopened._record_capabilities(['run_command', 'read_text_file', 'write_file'])
        self.assertEqual(json.loads(reopened.cap_path.read_text(encoding='utf-8')), manifest)

    def test_native_host_tools_start_without_node_mcp_server(self):
        store = Store(self.root / 'data')
        cfg = SimpleNamespace(id='test', user_name='Lan', tools={'enabled': True, 'host_execution': True, 'folder': 'data/test/workspace',
            'max_steps': 6, 'max_result_bytes': 8192})
        manager = FilesystemTools(self.root, cfg, store)
        names = {tool.name for tool in manager.tools}
        self.assertLessEqual({'run_command', 'read_text_file', 'write_file', 'list_directory'}, names)
        self.assertTrue(manager.host_ready)
        self.assertIsNone(manager.startup_notice)
        self.assertTrue((self.root / 'data' / 'test' / 'capabilities.json').exists())


class ToolLoopTests(unittest.TestCase):
    def setUp(self):
        # These tests isolate chat/tool dispatch; calendar workers have their own tests.
        calendar = patch('veil.life.life_records.LifeRecords.auto_record_enabled', return_value=False)
        calendar.start()
        self.addCleanup(calendar.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('test persona', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text('''name = "Peter"
provider = "fake"
persona = "persona/test.md"
max_output_tokens = 50
[providers.fake]
model = "fake"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[tools]
enabled = true
max_steps = 3
max_result_bytes = 200
''', encoding='utf-8')
        self.cfg = load_character(self.root, 'test')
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
        first = self.message([self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')])
        first.reasoning = 'provider words'
        final = self.message(content='Here is the summary.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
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
        tools = FilesystemTools.__new__(FilesystemTools)
        tools.workspace = self.root / 'workspace'
        tools.workspace.mkdir()
        target = tools.workspace / 'growth-journal.md'
        target.write_text('first', encoding='utf-8')
        tools.cfg = self.cfg
        tools.grant_path = self.root / 'append-grant.json'
        tools.host_ready = True
        tools.capability_event = None
        tools.tools = [SimpleNamespace(name='write_file', description='write_file', inputSchema={})]
        model = Mock(side_effect=[
            (self.message([self.tool_call('write_file',
                '{"operation":"append","path":"growth-journal.md","content":"\\n## 2026-10-20\\nsecond"}', 'append')]), 120, 30, 0),
            (self.message(content='Second entry added.'), 120, 20, 0)])
        approval = Mock(return_value='y')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools,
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
            call = self.tool_call('write_file', json.dumps({
                'operation': 'append',
                'path': str(target) if call_id == 'host' else target.name,
                'content': content,
            }), call_id)
            return self.message([call]), 100, 20, 0

        model = Mock(side_effect=[
            append_reply(' owner', 'host'), (self.message(content='Saved owner entry.'), 120, 20, 0),
            append_reply(' wake', 'wake'), (self.message(content='Saved wake entry.'), 120, 20, 0),
        ])
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools,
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

    def test_tool_log_records_argument_and_result_hashes(self):
        first = self.message([self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')])
        final = self.message(content='Here is the summary.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 150, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.invoke.return_value = ('one contents', '成功', 'one.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('read one'), 'Here is the summary.')
        rows = self.store.read('test/tools.jsonl')
        started = next(row for row in rows if row.get('state') == '进行中')
        finished = next(row for row in rows if row.get('state') == '成功')
        self.assertEqual(started['arguments_hash'], stable_hash({'path': 'one.txt'}))
        self.assertEqual(finished['arguments_hash'], stable_hash({'path': 'one.txt'}))
        self.assertEqual(finished['result_hash'], stable_hash('one contents'))
        self.assertEqual(len(finished['result_hash']), 40)

    def test_context_log_marks_preflight_and_real_call_diagnostics(self):
        first = self.message([self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')])
        final = self.message(content='Here is the summary.')
        responses = [first, final]
        seen = {'n': 0}

        def respond(messages, **kwargs):
            index = seen['n']
            seen['n'] += 1
            return responses[index], max(1, round(request_byte_size(messages, kwargs.get('tools')) * 0.2)), 20, 0, 'stop'

        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.invoke.return_value = ('one contents', '成功', 'one.txt')
        chat = Chat(self.cfg, self.store, self.budget, Mock(side_effect=respond), tools=tools,
                    output=lambda _: None)
        self.assertEqual(chat.send('read one'), 'Here is the summary.')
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

    def _tool_loop(self, responses, invoke_result, tool_names=('read_text_file',)):
        self.cfg.tools['max_steps'] = max(5, self.cfg.tools.get('max_steps', 3))
        tools = Mock()
        tools.tools = [SimpleNamespace(name=name, description=name, inputSchema={}) for name in tool_names]
        tools.capability_event = None
        tools.preview_summary = Mock(side_effect=lambda name, args: str(args.get('path') or name))
        tools.invoke.return_value = invoke_result
        chat = Chat(self.cfg, self.store, self.budget,
                    self._respond_with_proportional_usage(responses), tools=tools, output=lambda _: None)
        return chat, tools

    def test_repeated_read_result_still_reaches_the_model(self):
        call = self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')
        responses = [self.message([call]), self.message([call]), self.message(content='Done.')]
        chat, tools = self._tool_loop(responses, ('one contents', '成功', 'one.txt'))
        self.assertEqual(chat.send('read one twice'), 'Done.')
        self.assertEqual(tools.invoke.call_count, 2)
        third = chat.model.call_args_list[2].args[0]
        tool_text = [message.get('content') or '' for message in third if message.get('role') == 'tool']
        self.assertFalse(any('Same result as step 0' in text for text in tool_text))
        self.assertEqual(sum('one contents' in text for text in tool_text), 2)

    def test_dynamic_and_side_effect_results_are_not_compacted(self):
        peek = self.tool_call('web_fetch', '{"url":"https://example.invalid"}', 'peek')
        responses = [self.message([peek]), self.message([peek]), self.message(content='Done.')]
        chat, tools = self._tool_loop(responses, ('window text', '成功', 'page'),
                                      tool_names=('web_fetch',))
        self.assertEqual(chat.send('look twice'), 'Done.')
        self.assertEqual(tools.invoke.call_count, 2)
        third = chat.model.call_args_list[2].args[0]
        tool_text = [message.get('content') or '' for message in third if message.get('role') == 'tool']
        self.assertFalse(any('Same result as step' in text for text in tool_text))
        self.assertFalse(any('No new information in the last two tool batches' in (message.get('content') or '')
                             for message in third if message.get('role') == 'system'))

        write = self.tool_call('write_file', '{"path":"one.txt","content":"same"}', 'write')
        responses = [self.message([write]), self.message([write]), self.message(content='Done.')]
        chat, tools = self._tool_loop(responses, ('saved', '成功', 'one.txt'),
                                      tool_names=('write_file',))
        self.assertEqual(chat.send('write twice'), 'Done.')
        third = chat.model.call_args_list[2].args[0]
        tool_text = [message.get('content') or '' for message in third if message.get('role') == 'tool']
        self.assertEqual(sum('saved' in text for text in tool_text), 2)

    def test_side_effect_failure_keeps_the_full_error(self):
        write = self.tool_call('write_file', '{"path":"one.txt","content":"same"}', 'write')
        responses = [self.message([write]), self.message([write]), self.message(content='Done.')]
        chat, tools = self._tool_loop(responses, ('permission denied', '出错', 'one.txt'),
                                      tool_names=('write_file',))
        self.assertEqual(chat.send('write twice'), 'Done.')
        self.assertEqual(tools.invoke.call_count, 2)
        third = chat.model.call_args_list[2].args[0]
        tool_text = [message.get('content') or '' for message in third if message.get('role') == 'tool']
        self.assertEqual(sum('permission denied' in text for text in tool_text), 2)
        self.assertFalse(any('Same failure as step' in text for text in tool_text))

    def test_truncated_first_result_is_not_registered_for_dedup(self):
        call = self.tool_call('read_text_file', '{"path":"big.txt"}', 'big')
        responses = [self.message([call]), self.message([call]), self.message(content='Done.')]
        chat, tools = self._tool_loop(responses, ('x' * 50000, '成功', 'big.txt'))
        self.assertEqual(chat.send('read big twice'), 'Done.')
        self.assertEqual(tools.invoke.call_count, 2)
        third = chat.model.call_args_list[2].args[0]
        tool_text = [message.get('content') or '' for message in third if message.get('role') == 'tool']
        self.assertFalse(any('Same result as step' in text for text in tool_text))

    def test_no_progress_nudge_after_two_empty_batches(self):
        call = self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')
        responses = [self.message([call]), self.message([call]), self.message([call]),
                     self.message(content='Done.')]
        chat, tools = self._tool_loop(responses, ('one contents', '成功', 'one.txt'))
        self.assertEqual(chat.send('keep reading'), 'Done.')
        self.assertEqual(tools.invoke.call_count, 3)
        fourth = chat.model.call_args_list[3].args[0]
        self.assertTrue(any('No new information in the last two tool batches' in (message.get('content') or '')
                            for message in fourth if message.get('role') == 'system'))

    def test_same_failure_is_marked_instead_of_repeating_the_full_error(self):
        call = self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')
        responses = [self.message([call]), self.message([call]), self.message(content='Done.')]
        chat, tools = self._tool_loop(responses, ('boom', '出错', 'one.txt'))
        self.assertEqual(chat.send('try the same read'), 'Done.')
        self.assertEqual(tools.invoke.call_count, 2)
        second = chat.model.call_args_list[2].args[0]
        tool_text = [message.get('content') or '' for message in second if message.get('role') == 'tool']
        self.assertFalse(any('Same failure as step 0' in text for text in tool_text))

    def test_first_self_preview_shows_tools_and_capability_notice(self):
        tools = SimpleNamespace(
            tools=[SimpleNamespace(name='read_text_file', description='Read', inputSchema={})],
            capability_event='Capability update: read access is available in the fictional test folder.',
            description='You can read files in workspace.')
        model = Mock()
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools)
        output = []
        run_chat(chat, Mock(side_effect=['/self', '/quit']), output.append)
        self.assertNotIn('Capability update:', '\n'.join(output))
        self.assertIn('You can read files in workspace.', '\n'.join(output))
        model.assert_not_called()

    def test_hold_receipt_marks_unsent_draft_only_for_continuation(self):
        notice = 'The reply text you wrote alongside the tool call was not sent to'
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
                self.assertEqual(notice in tool_result, bool(draft))
                self.assertNotIn(notice, self.store.read('test/tools.jsonl')[-1].get('detail', ''))
                self.assertEqual(self.store.read('test/chat.jsonl')[-1]['content'], final.content)

    def test_multi_step_parallel_calls_and_chat_log_roles(self):
        first = self.message([
            self.tool_call('read_text_file', '{"path":"one.txt"}', 'one'),
            self.tool_call('read_text_file', '{"path":"two.txt"}', 'two')])
        final = self.message(content='Here is the summary.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 150, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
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
        # Ticket 226: the reasoning text of each step comes first, then that step's tool lines.
        self.assertEqual([(line.trace, line.request_id is not None) for line in output],
                         [('thought', True), ('tool', True), ('tool', True), ('thought', True)])
        self.assertEqual([str(line) for line in output if line.trace == 'thought'], ['thinking', 'thinking'])
        self.assertTrue(all(isinstance(line.elapsed, float) for line in output))
        self.assertGreater(self.budget.totals()[0], 0)

    def test_models_without_reasoning_text_only_show_tool_lines(self):
        first = self.message([self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')], reasoning=None)
        final = self.message(content='Done.', reasoning=None)
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 150, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.invoke.side_effect = [('one contents', '成功', 'one.txt')]
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        chat.send('read it')
        self.assertEqual([line.trace for line in output], ['tool'])
        self.assertEqual(str(output[0]), '🔧 Peter 用了 read_text_file：one.txt（成功）')


    def test_program_tool_failures_are_actionable_english_for_model_and_user(self):
        first = self.message([self.tool_call('write_file',
            '{"path":"report.md","content":"fictional"}', 'write')])
        final = self.message(content='I will ask before trying again.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='write_file', description='Write', inputSchema={})]
        tools.capability_event = None
        tools.invoke.return_value = ('Lan did not approve this write, so the file was not changed; request approval before retrying.', '被拒绝', 'report.md')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)

        self.assertEqual(chat.send('create a fictional report'), 'I will ask before trying again.')
        tool_result = model.call_args_list[1].args[0][-1]['content']
        expected = 'Lan did not approve this write, so the file was not changed; request approval before retrying.'
        self.assertEqual(tool_result, expected)
        self.assertNotRegex(tool_result, r'[\u3400-\u9fff]')
        self.assertTrue(any(expected in line for line in output))

    def test_memory_target_id_error_is_source_authored_english_and_passed_through(self):
        source = 'target_id must be an exact visible result from breath_search in this turn; search again and use its ID.'
        translated = model_tool_result('trace', source, '被拒绝')
        self.assertEqual(translated, source)
        self.assertIn('breath_search in this turn', translated)
        self.assertIn('use its ID', translated)

        task_state = 'The task status is invalid; choose active, paused, blocked, or completed.'
        self.assertEqual(model_tool_result('long_task_update', task_state, '被拒绝'), task_state)
        failure = 'The fictional file target is not available; choose a permitted path.'
        self.assertEqual(model_tool_result('read_text_file', failure, '被拒绝'), failure)
        digest = '{"path":"lab/archive/设计.md","byte_length":12000,"sha256":"abc"}'
        self.assertEqual(model_tool_result('lab_file_digest', digest, '成功'), digest)

    def test_invalid_json_is_returned_as_tool_error_and_counted(self):
        first = self.message([self.tool_call('read_text_file', '{bad', 'bad')])
        final = self.message(content='I could not read it.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        self.assertEqual(chat.send('read it'), 'I could not read it.')
        tools.invoke.assert_not_called()
        self.assertIn('arguments are not a valid JSON object', model.call_args_list[1].args[0][-1]['content'])
        self.assertIn('The tool received: {bad', model.call_args_list[1].args[0][-1]['content'])
        self.assertTrue(any('arguments are not a valid JSON object' in line for line in output))

    def test_empty_or_null_arguments_call_a_tool_without_parameters(self):
        # Ticket 147: some models send '' or 'null' for tools that take no arguments.
        for raw in ('', 'null'):
            first = self.message([self.tool_call('memory_catalog', raw, 'empty')])
            final = self.message(content='Listed.')
            model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
            tools = Mock()
            tools.tools = [SimpleNamespace(name='memory_catalog', description='List', inputSchema={})]
            tools.capability_event = None
            tools.invoke.return_value = ('{"items": []}', '成功', 'catalog')
            chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda *_: None)
            self.assertEqual(chat.send('list them'), 'Listed.')
            self.assertEqual(tools.invoke.call_args.args[:2], ('memory_catalog', {}))

    def test_tool_output_limit_is_reserved_sent_and_settled_without_raising_daily_cap(self):
        self.cfg.tools['max_output_tokens'] = 4096
        self.cfg.tools['max_steps'] = 2
        first = self.message([self.tool_call('write_file',
            '{"path":"journal.md","content":"hello"}', 'write')])
        final = self.message(content='Created journal.md.')
        model = Mock(side_effect=[(first, 100, 2048, 0), (final, 120, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='write_file', description='Write', inputSchema={})]
        tools.capability_event = None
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

    def test_length_finish_refuses_partial_write_and_recovers_at_most_once(self):
        first = self.message([self.tool_call('write_file',
            '{"path":"journal.md","content":"partial"}', 'write')])
        model = Mock(return_value=(first, 100, 50, 0, 'length'))
        tools = Mock()
        tools.tools = [SimpleNamespace(name='write_file', description='Write', inputSchema={})]
        tools.capability_event = None
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        self.assertIn('output limit', chat.send('create journal.md'))
        tools.invoke.assert_not_called()
        self.assertEqual(model.call_count, 2)
        self.assertTrue(any('output limit' in line for line in output))

    def test_output_recovery_keeps_confirmed_write_and_discards_truncated_json(self):
        self.cfg.tools['max_steps'] = 5
        self.cfg.tools['max_output_tokens'] = 1024
        first = self.message([self.tool_call('write_file', '{"operation":"append","path":"one","content":"kept"}', 'ok')])
        partial = self.message([self.tool_call('write_file', '{"operation":"append","path":"two","content":"BROKEN', 'bad')])
        recovered = self.message([self.tool_call('write_file', '{"operation":"append","path":"two","content":"small"}', 'new')])
        snapshots = []
        replies = iter([(first, 100, 20, 0), (partial, 120, 1024, 0, 'length'),
                        (recovered, 140, 20, 0), (self.message(content='done'), 160, 20, 0)])
        def model(messages, **kwargs):
            snapshots.append(json.loads(json.dumps(messages)))
            return next(replies)
        tools = Mock()
        tools.tools = [SimpleNamespace(name='write_file', description='Write', inputSchema={})]
        tools.capability_event = None
        tools.invoke.side_effect = [('kept', '成功', 'one'), ('small', '成功', 'two')]
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('continue'), 'done')
        self.assertEqual(tools.invoke.call_count, 2)
        serialized = json.dumps(snapshots[2])
        self.assertNotIn('BROKEN', serialized)
        self.assertIn('kept', serialized)
        self.assertEqual(chat.tool_stop_reason, '')
        self.assert_completed_tool_calls(self.store.read('test/tools.jsonl'), 2)
        self.assertEqual(self.budget.totals()[2], 0)

    def test_output_recovery_respects_remaining_steps(self):
        self.cfg.tools['max_steps'] = 1
        partial = self.message([self.tool_call('write_file', '{', 'bad')])
        model = Mock(return_value=(partial, 100, 50, 0, 'length'))
        tools = Mock(tools=[SimpleNamespace(name='write_file', description='Write', inputSchema={})],
                     capability_event=None)
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertIn('this step did not run', chat.send('continue'))
        model.assert_called_once()
        tools.invoke.assert_not_called()
        self.assertEqual(self.budget.totals()[2], 0)

    def test_length_finish_keeps_text_when_no_tool_was_called(self):
        self.cfg.tools['max_output_tokens'] = 10
        model = Mock(side_effect=[(self.message(content='A partial ans'), 100, 50, 0, 'length'),
                                 (self.message(content='answer.'), 120, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='write_file', description='Write', inputSchema={})]
        tools.capability_event = None
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('explain this'), 'A partial answer.')
        self.assertEqual(model.call_count, 2)
        self.assertEqual(model.call_args_list[1].kwargs['max_tokens'], self.cfg.max_output_tokens)
        self.assertEqual(chat.tool_stop_reason, '')
        reservations = [row for row in self.store.read('costs.jsonl') if row.get('type') == 'reserve']
        output_only = (self.cfg.max_output_tokens * self.cfg.provider['output_cny_per_million']) / Decimal(1_000_000)
        full_window = (self.cfg.provider['max_input_tokens'] * self.cfg.provider['input_cny_per_million']
                       + self.cfg.max_output_tokens * self.cfg.provider['output_cny_per_million']) / Decimal(1_000_000)
        self.assertGreater(Decimal(reservations[1]['amount']), output_only)
        self.assertLess(Decimal(reservations[1]['amount']), full_window)
        tools.invoke.assert_not_called()

    def test_length_finish_with_no_text_is_reported_not_silent(self):
        self.cfg.tools['max_output_tokens'] = 10
        model = Mock(return_value=(self.message(content=''), 100, 50, 0, 'length'))
        tools = Mock()
        tools.tools = [SimpleNamespace(name='write_file', description='Write', inputSchema={})]
        tools.capability_event = None
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)

        with self.assertRaises(RequestFailed) as caught:
            chat.send('explain this')

        self.assertIn('空内容', str(caught.exception))
        self.assertEqual(model.call_count, 2)
        diagnostics = [row for row in self.store.read('test/memory/_agent/diagnostics.jsonl')
                       if row.get('code') == 'empty_reply']
        self.assertEqual(diagnostics[-1]['finish_reason'], 'length')
        self.assertFalse(any(row.get('role') == 'assistant'
                             for row in self.store.read('test/chat.jsonl')))

    def test_forced_reply_empty_retry_reserves_and_settles_its_cost(self):
        model = Mock(side_effect=[(self.message(content=''), 100, 50, 0, 'length'),
                                 (self.message(content='actual reply'), 120, 20, 0)])
        chat = Chat(self.cfg, self.store, self.budget, model, output=lambda _: None)

        self.assertEqual(chat.send('reply now', force_reply=True), 'actual reply')

        rows = self.store.read('costs.jsonl')
        self.assertEqual(len([row for row in rows if row.get('type') == 'dispatch']), 2)
        self.assertEqual(len([row for row in rows if row.get('type') == 'settle'
                              and row.get('accounting') != 'request-not-sent']), 2)
        self.assertEqual(self.budget.totals()[2], 0)

    def test_continuation_failure_preserves_partial_reply_and_reports_separately(self):
        output = []
        model = Mock(side_effect=[(self.message(content='A partial sentence'), 100, 50, 0, 'length'),
                                 ValueError('maximum context length exceeded')])
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)

        reply = chat.send('finish this')

        self.assertEqual(reply, 'A partial sentence')
        assistant_rows = [row for row in self.store.read('test/chat.jsonl')
                          if row.get('role') == 'assistant']
        self.assertEqual(assistant_rows[-1]['content'], reply)
        self.assertTrue(any(getattr(item, 'is_error', False) for item in output))
        self.assertEqual(chat.tool_stop_reason, str(output[-1]))

    def test_continuation_does_not_swallow_dispatch_ledger_failure(self):
        model = Mock(return_value=(self.message(content='A partial sentence'), 100, 50, 0, 'length'))
        chat = Chat(self.cfg, self.store, self.budget, model, output=lambda _: None)
        with patch.object(self.budget, 'mark_dispatched', side_effect=[None, UserError('ledger write failed')]):
            with self.assertRaisesRegex(UserError, 'ledger write failed'):
                chat.send('finish this')
        model.assert_called_once()

    def test_cancelled_continuation_preserves_partial_reply(self):
        output = []
        model = Mock(side_effect=[(self.message(content='A partial sentence'), 100, 50, 0, 'length'),
                                 KeyboardInterrupt()])
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)

        self.assertEqual(chat.send('finish this'), 'A partial sentence')
        self.assertEqual([row['content'] for row in self.store.read('test/chat.jsonl')
                          if row.get('role') == 'assistant'], ['A partial sentence'])
        self.assertTrue(any(getattr(item, 'is_error', False) for item in output))

    def test_user_stop_during_continuation_drops_unsent_draft(self):
        output = []
        calls = [0]
        chat = None
        def model(*_args, **_kwargs):
            calls[0] += 1
            if calls[0] == 2:
                chat.user_stop.set()
                return self.message(content='and finished.'), 120, 20, 0
            return self.message(content='A partial sentence'), 100, 50, 0, 'length'
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)

        with self.assertRaisesRegex(RequestFailed, '已停止'):
            chat.send('finish this')
        self.assertFalse(any(row.get('role') == 'assistant' for row in self.store.read('test/chat.jsonl')))

    def test_long_continuation_overlap_is_removed(self):
        repeated = 'already said ' * 200
        self.assertEqual(join_reply_continuation('Before. ' + repeated,
                                                 repeated + 'and finished.'),
                         'Before. ' + repeated + 'and finished.')

    def test_plain_reply_continuation_stops_after_one_retry(self):
        output = []
        model = Mock(side_effect=[(self.message(content='A partial answer.'), 100, 50, 0, 'length'),
                                 (self.message(content=' Still incomplete.'), 120, 50, 0, 'length')])
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)

        reply = chat.send('explain this')

        self.assertEqual(reply, 'A partial answer. Still incomplete.')
        self.assertEqual(model.call_count, 2)
        self.assertEqual(chat.tool_stop_reason, '模型回复达到输出上限，结果不完整。')
        self.assertEqual([str(item) for item in output if getattr(item, 'is_error', False)],
                         ['模型回复达到输出上限，结果不完整。'])

    def test_chat_permission_still_needs_terminal_y_and_shows_refusal(self):
        tools = FilesystemTools.__new__(FilesystemTools)
        tools.workspace = self.root / 'workspace'
        tools.workspace.mkdir()
        tools.tools = [SimpleNamespace(name='write_file', description='Write', inputSchema={})]
        tools.capability_event = None
        tools.cfg = SimpleNamespace(id='test', user_name='Lan', tools={**self.cfg.tools, 'persistent_append_file': 'growth-journal.md'})
        call = self.message([self.tool_call('write_file',
            '{"path":"growth-journal.md","content":"fictional entry"}', 'write')])
        for approval, expected_state in [('n', '被拒绝'), ('y', '成功')]:
            with self.subTest(approval=approval):
                model = Mock(side_effect=[(call, 100, 40, 0),
                                          (self.message(content='done'), 120, 20, 0)])
                output = []
                chat = Chat(self.cfg, self.store, self.budget, model, tools=tools,
                            approval=Mock(return_value=approval), output=output.append)
                chat.send('I agree to create the journal')
                self.assertTrue(any(expected_state in line for line in output))
                self.assertEqual((tools.workspace / 'growth-journal.md').exists(), approval == 'y')
                if approval == 'n':
                    self.assertTrue(any('Lan did not approve this write' in line for line in output))
                else:
                    self.assertEqual((tools.workspace / 'growth-journal.md').read_text(encoding='utf-8'),
                                     'fictional entry')

    def test_larger_tool_reservation_still_obeys_daily_cap(self):
        self.cfg.tools['max_output_tokens'] = 4096
        self.budget.daily = Decimal('0.02')
        tools = Mock()
        tools.tools = [SimpleNamespace(name='write_file', description='Write', inputSchema={})]
        tools.capability_event = None
        model = Mock()
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools)
        from veil.core.veil_agent import BudgetExceeded
        with self.assertRaises(BudgetExceeded):
            chat.send('create a journal')
        model.assert_not_called()
        tools.invoke.assert_not_called()

    def test_max_steps_stops_without_another_model_request(self):
        self.cfg.tools['max_steps'] = 2
        first = self.message([self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')])
        final_unexpected_call = self.message([self.tool_call('read_text_file', '{"path":"two.txt"}', 'two')])
        model = Mock(side_effect=[(first, 100, 20, 0), (final_unexpected_call, 100, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.invoke.return_value = ('contents', '成功', 'one.txt')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        chat.investigation.record('Investigate A.', 'request-0', 'read_text_file',
                                  {'path': 'old.txt'}, '成功', 'old.txt', 'confirmed fact')
        chat.investigation.interrupt('step_limit', 'request-0')
        self.assertEqual(chat.send('继续'), 'The tool-step limit for this request has been reached.')
        self.assertEqual(model.call_count, 2)
        self.assertEqual(tools.invoke.call_count, 1)
        self.assertIn('The tool-step limit for this request has been reached.', output)
        self.assertEqual(chat.investigation.read()['status'], 'interrupted')
        self.assertEqual(chat.investigation.read()['reason'], 'step_limit')

    def test_raw_tool_text_on_the_last_step_is_a_step_limit(self):
        self.cfg.tools['max_steps'] = 2
        first = self.message([self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')])
        raw = self.message(content='<|DSML|tool_calls><|DSML|invoke name="read_the_notes">')
        model = Mock(side_effect=[(first, 100, 20, 0), (raw, 100, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.preview_summary.return_value = 'one.txt'
        tools.invoke.return_value = ('contents', '成功', 'one.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda *_: None)

        self.assertEqual(chat.send('read it'), 'The tool-step limit for this request has been reached.')
        self.assertEqual(tools.invoke.call_count, 1)
        saved = chat.investigation.read()
        self.assertEqual(saved['status'], 'interrupted')
        self.assertEqual(saved['reason'], 'step_limit')

    def test_production_alias_is_recorded_as_read_only_in_checkpoint(self):
        self.cfg.tool_aliases = {'read_text_file': 'read_the_notes'}
        self.cfg.tools['max_steps'] = 2
        first = self.message([self.tool_call('read_the_notes', '{"path":"one.txt"}', 'one')])
        second = self.message([self.tool_call('read_the_notes', '{"path":"two.txt"}', 'two')])
        model = Mock(side_effect=[(first, 100, 20, 0), (second, 100, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.preview_summary.return_value = 'one.txt'
        tools.invoke.return_value = ('contents', '成功', 'one.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda *_: None)
        chat.send('read it')

        saved = chat.investigation.read()
        self.assertEqual(saved['status'], 'interrupted')
        self.assertEqual(saved['evidence'][0]['tool'], 'read_the_notes')
        self.assertTrue(saved['evidence'][0]['read_only'])
        self.assertEqual(tools.invoke.call_args.args[0], 'read_text_file')
        self.assertIsNone(chat.investigation.resume_guard(
            'read_the_notes', {'path': 'one.txt'}))

    def test_final_step_uses_existing_tool_results_without_offering_more_tools(self):
        self.cfg.tools['max_steps'] = 2
        first = self.message([self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')])
        final = self.message(content='The file says hello.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 130, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.invoke.return_value = ('hello', '成功', 'one.txt')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        from veil.chat.tool_turn import ToolTurn
        execute = ToolTurn._execute_tool_calls
        hint = 'Tool steps are finished.'

        def check_preflight(turn, step, message, offered):
            self.assertTrue(any(row['content'].startswith(hint) for row in turn.loop_messages
                                if row['role'] == 'system' and isinstance(row['content'], str)))
            return execute(turn, step, message, offered)

        with patch.object(ToolTurn, '_execute_tool_calls', check_preflight):
            self.assertEqual(chat.send('read it'), 'The file says hello.')
        self.assertEqual(sum(1 for row in model.call_args_list[1].args[0]
                             if isinstance(row.get('content'), str) and row['content'].startswith(hint)), 1)
        self.assertEqual(model.call_count, 2)
        self.assertIsNotNone(model.call_args_list[0].kwargs['tools'])
        self.assertIsNone(model.call_args_list[1].kwargs['tools'])
        self.assertIn('The tool-step limit for this request has been reached.', output)
        costs = self.store.read('costs.jsonl')
        self.assertEqual(len([row for row in costs if row['type'] == 'dispatch']), 2)
        self.assertEqual(len([row for row in costs if row['type'] == 'settle'
                              and row.get('accounting') != 'request-not-sent']), 2)

    def test_final_truncated_reply_keeps_confirmed_tool_evidence_resumable(self):
        self.cfg.tools['max_steps'] = 2
        first = self.message([self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')])
        final = self.message(content='The file says')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 130, 20, 0, 'length')])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.invoke.return_value = ('hello', '成功', 'one.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda *_: None)

        self.assertEqual(chat.send('read it'), 'The file says')
        checkpoint = chat.investigation.read()
        self.assertEqual((checkpoint['status'], checkpoint['reason']), ('interrupted', 'output_limit'))
        self.assertIn('hello', checkpoint['evidence'][0]['evidence'])
        tools.invoke.assert_called_once()

    def test_truncated_tool_retry_preserves_checkpoint_and_does_not_write(self):
        self.cfg.tools['max_steps'] = 5
        first = self.message([self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')])
        partial = self.message([self.tool_call('write_file', '{"path":"two.txt"', 'broken')])
        model = Mock(side_effect=[(first, 100, 20, 0), (partial, 130, 20, 0, 'length'),
                                 (partial, 130, 20, 0, 'length')])
        tools = Mock(tools=[SimpleNamespace(name=name, description=name, inputSchema={})
                            for name in ('read_text_file', 'write_file')], capability_event=None)
        tools.invoke.return_value = ('hello', '成功', 'one.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)

        self.assertIn('this step did not run', chat.send('Read then write.'))
        checkpoint = chat.investigation.read()
        self.assertEqual((checkpoint['status'], checkpoint['reason']), ('interrupted', 'output_limit'))
        self.assertIn('hello', checkpoint['evidence'][0]['evidence'])
        self.assertIsNotNone(model.call_args.kwargs['tools'])
        tools.invoke.assert_called_once()

    def test_failed_truncated_text_continuation_preserves_checkpoint_and_prefix(self):
        self.cfg.tools['max_steps'] = 5
        first = self.message([self.tool_call('read_text_file', '{"path":"one.txt"}', 'one')])
        partial = self.message(content='The file says')
        model = Mock(side_effect=[(first, 100, 20, 0), (partial, 130, 20, 0, 'length'),
                                 ConnectionError('Provider unreachable')])
        tools = Mock(tools=[SimpleNamespace(name='read_text_file', description='Read', inputSchema={})],
                     capability_event=None)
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
        first = self.message([self.tool_call('write_file',
            '{"path":"summary.txt","content":"new"}', 'write')])
        model = Mock(return_value=(first, 100, 20, 0))
        tools = Mock()
        tools.tools = [SimpleNamespace(name='write_file', description='Write', inputSchema={})]
        tools.capability_event = None
        tools.preview_summary.return_value = 'summary.txt'
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        self.assertEqual(chat.send('write it'), 'The spending limit for this request has been reached; no further tools ran.')
        tools.invoke.assert_not_called()
        self.assertEqual(model.call_count, 1)
        self.assertTrue(any(str(line).startswith('🔧 Mira 用了 write_file：summary.txt（被拒绝）')
                            and 'spending limit' in line for line in output))
        logs = self.store.read('test/tools.jsonl')
        self.assertEqual(logs[0]['state'], '被拒绝')

    def test_short_result_runs_even_when_maximum_result_could_overflow(self):
        self.cfg.tools['max_result_bytes'] = 6000
        first = self.message([self.tool_call('read_text_file', '{"path":"large.txt"}', 'read')])
        final = self.message(content='The file says hello.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.preview_summary.return_value = 'large.txt'
        tools.invoke.return_value = ('hello', '成功', 'large.txt')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        self.assertEqual(chat.send('read it'), 'The file says hello.')
        tools.invoke.assert_called_once()
        self.assertEqual(model.call_args_list[1].args[0][-1]['content'], 'hello')

    def test_windows_reported_read_tools_all_run_for_short_results(self):
        self.cfg.tools['max_result_bytes'] = 6000
        names = ('list_directory', 'list_directory', 'read_text_file')
        first = self.message([self.tool_call(name, json.dumps({'path': 'test.txt',
            **({'operation': 'info'} if index == 1 else {})}), f'call-{index}') for index, name in enumerate(names)])
        final = self.message(content='test.txt contains hello')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name=name, description=name, inputSchema={}) for name in dict.fromkeys(names)]
        tools.capability_event = None
        tools.invoke.side_effect = [(name + ': hello', '成功', 'test.txt') for name in names]
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('inspect test.txt'), 'test.txt contains hello')
        self.assertEqual([call.args[0] for call in tools.invoke.call_args_list], list(names))
        self.assertEqual([row['content'] for row in model.call_args_list[1].args[0][-3:]],
                         [name + ': hello' for name in names])

    def test_oversized_tool_call_record_refuses_write_before_approval(self):
        first = self.message([self.tool_call('write_file',
            '{"path":"new.txt","content":"hello"}', 'write')], reasoning='x' * 14000)
        model = Mock(return_value=(first, 100, 20, 0))
        tools = Mock()
        tools.tools = [SimpleNamespace(name='write_file', description='Write', inputSchema={})]
        tools.capability_event = None
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        with self.assertRaises(RequestFailed):
            chat.send('write it')
        tools.invoke.assert_not_called()

    def test_context_overflow_keeps_a_ready_bubble_without_starting_adjacent_work(self):
        first = self.message([
            self.tool_call('write_file', '{"path":"new.txt","content":"hello"}', 'write'),
            self.tool_call('send_message', '{"text":"I am here."}', 'say'),
        ], reasoning='x' * 14000)
        model = Mock(return_value=(first, 100, 20, 0))
        tools = Mock()
        tools.tools = [SimpleNamespace(name='write_file', description='Write', inputSchema={})]
        tools.capability_event = None
        outputs = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=outputs.append)
        self.assertEqual(chat.send('write it'), 'I am here.')
        tools.invoke.assert_not_called()
        self.assertEqual(model.call_count, 1)
        rows = self.store.read('test/tools.jsonl')
        self.assertEqual([row['state'] for row in rows if row.get('tool')=='write_file'], ['被拒绝'])
        self.assertEqual([row['state'] for row in rows if row.get('tool')=='send_message'], ['进行中', '成功'])
        saved = self.store.read('test/chat.jsonl')
        self.assertEqual([row['content'] for row in saved if row.get('role')=='assistant'], ['I am here.'])

    def test_measured_prompt_baseline_keeps_room_for_next_tool_record(self):
        first = self.message([self.tool_call('write_file',
            '{"path":"lab/new.md","content":"hello"}', 'write')], reasoning='x' * 8000)
        responses = [first, self.message(content='Saved.')]
        seen = {'n': 0}

        def respond(messages, **_kwargs):
            index = seen['n']
            seen['n'] += 1
            return responses[index], max(1, round(request_byte_size(messages, _kwargs.get('tools')) * 0.1)), 20, 0

        model = Mock(side_effect=respond)
        tools = Mock()
        tools.tools = [SimpleNamespace(name='write_file', description='Write', inputSchema={})]
        tools.capability_event = None
        tools.invoke.return_value = ('saved', '成功', 'lab/new.md')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('write it'), 'Saved.')
        self.assertEqual(tools.invoke.call_count, 1)
        self.assertEqual(model.call_count, 2)

    def test_real_result_over_limit_is_truncated_to_fit(self):
        self.cfg.tools['max_result_bytes'] = 6000
        self.store.append('test/chat.jsonl', {'role': 'user', 'content': 'old ' + 'x' * 2100})
        self.store.append('test/chat.jsonl', {'role': 'assistant', 'content': 'old answer'})
        first = self.message([self.tool_call('read_text_file', '{"path":"large.txt"}', 'read')])
        final = self.message(content='The result was too long.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.invoke.return_value = ('中文片段 English data ' * 1500, '成功', 'large.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('read it'), 'The result was too long.')
        forwarded = model.call_args_list[1].args[0][-1]['content']
        self.assertIn('中文片段 English data', forwarded)
        self.assertIn('结果已截断', forwarded)
        self.assertEqual(chat.last_tool_summaries[0]['result_state'], '已截断')
        activity = self.store.read('test/tools.jsonl')[-1]
        self.assertEqual(activity['result_state'], '已截断')
        self.assertIn('中文片段 English data', activity['detail'])
        self.assertNotIn('结果已截断', activity['detail'])
        self.assertTrue(any(timeline_payload(m.get('content')).startswith('old ') for m in model.call_args_list[1].args[0]))

    def test_truncated_preview_does_not_claim_omitted_screenshot_was_seen(self):
        from veil.life.lab_preview import LabPreviewResult
        self.cfg.tools['max_steps'] = 2
        preview = LabPreviewResult('Screenshot captured: yes.\n' + 'secret ' * 15000,
                                   'data:image/png;base64,aGVsbG8=')
        first = self.message([self.tool_call('read_text_file', '{"path":"preview"}', 'preview')])
        final = self.message(content='The preview text was read.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.invoke.return_value = (preview, '成功', 'preview')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)

        self.assertEqual(chat.send('read preview'), 'The preview text was read.')
        request = model.call_args_list[1].args[0]
        forwarded = next(message['content'] for message in request
                         if message.get('role') == 'tool' and message.get('tool_call_id') == 'preview')
        self.assertTrue(any(row['role'] == 'system' and 'Tool steps are finished' in row['content']
                            for row in request))
        self.assertIn('Screenshot was not sent to the model', forwarded)
        self.assertNotIn('Screenshot captured: yes.', forwarded)
        self.assertRegex(forwarded, '结果已截断|工具结果已缩短')

    def test_eight_large_results_mask_older_results_and_keep_latest_before_send(self):
        self.cfg.tools['max_steps'] = 12
        self.cfg.provider['max_input_tokens'] = 18000
        calls = [self.message([self.tool_call('read_text_file', '{"path":"source-%d"}' % i,
                                               'read-%d' % i)]) for i in range(8)]
        calls += [self.message([self.tool_call('send_message',
                                               '{"text":"I checked eight sources."}', 'send')]),
                  self.message(content='I checked eight sources.')]
        responses = iter(calls)
        requests = []
        def model(messages, **kwargs):
            requests.append(json.loads(json.dumps(messages, ensure_ascii=False)))
            prompt_tokens = max(100, request_byte_size(messages, kwargs.get('tools')) // 2)
            self.assertLessEqual(prompt_tokens, self.cfg.provider['max_input_tokens'])
            return next(responses), prompt_tokens, 20, 0
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={}),
                       SimpleNamespace(name='send_message', description='Send', inputSchema={})]
        tools.capability_event = None
        tools.invoke.side_effect = lambda name, args, _approval=None: (
            ('source-%s ' % args['path'][-1]) + ('x' * 5990), '成功', args['path'])
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)

        reply = chat.send('查八个来源')

        self.assertEqual(reply, 'I checked eight sources.')
        self.assertEqual(len(chat.sent_message_ids), 1)
        send_request = requests[8]
        read_results = [m['content'] for m in send_request
                        if m.get('role') == 'tool' and m.get('tool_call_id', '').startswith('read-')]
        self.assertEqual(len(read_results), 8)
        self.assertTrue(any('这条较早的工具结果已缩短' in result for result in read_results))
        self.assertTrue(read_results[-1].endswith('x' * 5990))
        self.assertTrue(any(item.get('result_state') == '已截断'
                            for item in chat.last_tool_summaries[:7]))
        rows = self.store.read('test/tools.jsonl')
        latest_read = next(row for row in reversed(rows)
                           if row.get('tool') == 'read_text_file' and row.get('path') == 'source-0')
        self.assertEqual(latest_read['result_state'], '已截断')
        masked_rows = [row for row in rows
                       if row.get('tool') == 'read_text_file' and row.get('path') == 'source-0']
        masked_call_ids = {row.get('call_id') for row in masked_rows}
        self.assertEqual(len(masked_call_ids), 1)
        self.assertTrue(next(iter(masked_call_ids)))

    def test_length_stop_raises_request_failed_without_peter_reply(self):
        first = self.message([self.tool_call('read_text_file', '{"path":"x"}', 'read')],
                             reasoning='r' * 12000)
        model = Mock(return_value=(first, 100, 20, 0))
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)

        with self.assertRaises(RequestFailed):
            chat.send('read it')

        self.assertFalse(any(line.startswith('Peter: ') for line in output))
        self.assertEqual(len([row for row in self.store.read('test/chat.jsonl')
                              if row.get('role') == 'assistant']), 0)
        tools.invoke.assert_not_called()

    def test_length_stop_returns_already_sent_message_without_raising(self):
        first = self.message([self.tool_call('send_message', '{"text":"Found one source.","done":false}', 'send')])
        second = self.message([self.tool_call('read_text_file', '{"path":"x"}', 'read')],
                              reasoning='r' * 30000)
        model = Mock(side_effect=[(first, 100, 20, 0), (second, 100, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={}),
                       SimpleNamespace(name='send_message', description='Send', inputSchema={})]
        tools.capability_event = None
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)

        reply = chat.send('查来源')

        self.assertEqual(reply, 'Found one source.')
        self.assertTrue(chat.reply_displayed)
        self.assertEqual(chat.investigation.read()['status'], 'interrupted')
        tools.invoke.assert_not_called()

    def test_calibrated_social_schema_expansion_fits_the_65k_model_limit(self):
        self.cfg.provider['max_input_tokens'] = 65_536
        self.cfg.tools['tool_groups'] = ('social',)
        request_id, _ = self.budget.reserve(self.cfg)
        self.budget.settle(request_id, self.cfg, 12_000, 20, 0, input_bytes=60_000)

        social_schema = {'type': 'function', 'function': {
            'name': 'mcp__galatea_garden__get_thread', 'description': 'x' * 150_000,
            'parameters': {'type': 'object', 'properties': {}}}}
        expand = self.tool_call('expand_capability', '{"groups":["social"]}', 'expand')
        read = self.tool_call('mcp__galatea_garden__get_thread', '{}', 'read')
        responses = [self.message([expand]), self.message([read]),
                     self.message(content='I read the posts and finished the reply.')]
        requests = []
        stable_facts = []
        capability_states = []

        def model(messages, *, tools=None, **_kwargs):
            requests.append(tools)
            stable_facts.append(next(row['content'] for row in messages
                                     if str(row.get('content')).startswith('SYSTEM FACTS')))
            capability_states.append(next(row['content'] for row in messages
                                          if str(row.get('content')).startswith('CURRENT CAPABILITIES')))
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
        self.assertNotEqual(capability_states[0], capability_states[1])
        self.assertIn(f'{len(requests[1])} callable tools', capability_states[1])
        chat.mcp_services.invoke.assert_called_once()
        diagnostics = [row for row in self.store.read('test/context-log.jsonl')
                       if row.get('kind') == 'tool_step_context']
        expanded = next(row for row in diagnostics if row['tool_schema_bytes'] > 150_000)
        self.assertEqual(expanded['model_input_limit'], 65_536)
        self.assertLess(expanded['estimated_input_tokens'], expanded['model_input_limit'])
        self.assertEqual(expanded['actual_input_tokens'], round(expanded['actual_input_bytes'] * 0.2))

    def test_context_limit_stop_is_an_error_not_a_peter_reply(self):
        self.cfg.name = 'Mira'
        self.cfg.tools['tool_groups'] = ('social',)
        social_schema = {'type': 'function', 'function': {
            'name': 'mcp__galatea_garden__get_thread', 'description': 'x' * 100_000,
            'parameters': {'type': 'object', 'properties': {}}}}
        model = Mock(side_effect=lambda messages, **_kwargs: (
            self.message([self.tool_call('expand_capability', '{"groups":["social"]}', 'expand')]),
            max(1, round(request_byte_size(messages, _kwargs.get('tools')) * 0.1)), 20, 0))
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)
        chat.mcp_services = Mock()
        chat.mcp_services.schemas.return_value = [social_schema]

        reply = chat.send('Read the source.')

        self.assertEqual(reply, '')
        self.assertTrue(chat.reply_displayed)
        self.assertEqual([str(item) for item in output if getattr(item, 'is_error', False)],
                         ['本轮上下文达到长度上限，已停止后续步骤。'])
        assistant_rows = [row for row in self.store.read('test/chat.jsonl')
                          if row.get('role') == 'assistant']
        self.assertEqual(assistant_rows, [])
        self.assertEqual(model.call_count, 1)
        chat.mcp_services.invoke.assert_not_called()
        self.assertTrue(any(str(item).startswith('🔧 Mira 用了 expand_capability：') for item in output))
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

    def test_length_stop_still_executes_send_message_from_same_tool_batch(self):
        response = self.message([
            self.tool_call('read_text_file', '{"path":"x"}', 'read'),
            self.tool_call('send_message', '{"text":"The result is ready."}', 'send')],
            reasoning='r' * 30000)
        model = Mock(return_value=(response, 100, 20, 0))
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={}),
                       SimpleNamespace(name='send_message', description='Send', inputSchema={})]
        tools.capability_event = None
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)

        reply = chat.send('查完后告诉我')

        self.assertEqual(reply, 'The result is ready.')
        self.assertEqual(len(chat.sent_message_ids), 1)
        send = next(row for row in chat.investigation.read()['evidence']
                    if row['tool'] == 'send_message')
        self.assertEqual(send['state'], '成功')
        self.assertFalse(send['read_only'])
        self.assertIn('already completed', chat.investigation.resume_guard(
            'send_message', {'text': 'The result is ready.'}))
        tools.invoke.assert_not_called()

    def test_tool_result_drops_oldest_history_round_before_reply(self):
        self.cfg.tools['max_result_bytes'] = 6000
        self.store.append('test/chat.jsonl', {'role': 'user', 'content': 'old ' + 'x' * 2100})
        self.store.append('test/chat.jsonl', {'role': 'assistant', 'content': 'old answer'})
        first = self.message([self.tool_call('read_text_file', '{"path":"test.txt"}', 'read')])
        final = self.message(content='The file has test data.')
        requests = []
        responses = [first, final]
        def model(messages, **_kwargs):
            requests.append(json.loads(json.dumps(messages)))
            # Report a prompt size that matches the request, as a real provider would.
            return responses[len(requests) - 1], min(6000, len(json.dumps(messages, ensure_ascii=False).encode('utf-8')) + 256 * len(messages) + 500), 20, 0
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.invoke.return_value = ('test data ' * 80, '成功', 'test.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        self.assertEqual(chat.send('read test.txt'), 'The file has test data.')
        first_request, second_request = requests
        self.assertTrue(any(timeline_payload(m.get('content')).startswith('old ') for m in first_request))
        self.assertFalse(any(timeline_payload(m.get('content')).startswith('old ') for m in second_request))
        self.assertEqual(second_request[-1]['content'], 'test data ' * 80)
        self.assertIsNotNone(chat.trim_note)

    def test_internal_tool_failure_is_a_program_fault_with_a_trackable_id(self):
        # 工单 415：工具内部异常不再被说成「参数不是合法 JSON」，也不能把异常原文
        # （可能带本机路径）发给模型或写进活动账本；原文只留在本机 tool-errors.jsonl。
        first = self.message([self.tool_call('read_text_file', '{"path": "lab/notes.txt"}', 'boom')])
        final = self.message(content='It failed inside the program.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.invoke.side_effect = ValueError(r'C:\Users\lan\Documents\secret.txt is locked')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        self.assertEqual(chat.send('read it'), 'It failed inside the program.')
        tool_message = model.call_args_list[1].args[0][-1]['content']
        self.assertIn('failed inside the program', tool_message)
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
        self.assertIn('secret.txt', errors[-1]['traceback'])

    def test_tool_refusal_carries_reason_received_arguments_and_known_fix(self):
        # 工单 415：工具说得出原因和改法时，Peter 收到「原因 + 收到的参数 + 怎么改」；
        # 活动账本同时写中文的原因、收到参数和改法。
        result = tool_failures.refusal(
            'read_text_file needs one path.', fix='Call it with {"path": "lab/notes.txt"}.',
            received={'path': ''}, detail='参数无效：需要一个 path。')
        first = self.message([self.tool_call('read_text_file', '{"path": ""}', 'nofile')])
        final = self.message(content='I will read a real file.')
        model = Mock(side_effect=[(first, 100, 20, 0), (final, 120, 20, 0)])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.capability_event = None
        tools.invoke.return_value = (result, '被拒绝', 'notes.txt')
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=lambda *_: None)
        self.assertEqual(chat.send('read it'), 'I will read a real file.')
        tool_message = model.call_args_list[1].args[0][-1]['content']
        self.assertTrue(tool_message.startswith('read_text_file needs one path.'))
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
        calls = [self.tool_call('send_message', json.dumps({'text': text}), str(i))
                 for i, text in enumerate(texts)]
        model = Mock(side_effect=[(self.message(calls), 100, 40, 0), (self.message(content=''), 120, 5, 0)])
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)
        run_chat(chat, Mock(side_effect=['hello', '/quit']), output.append)
        self.assertEqual([s for s in output if s.startswith('Peter: ')], ['Peter: ' + t for t in texts])
        self.assertEqual(model.call_count, 1)
        rows = self.store.read('test/chat.jsonl')
        self.assertEqual([r['content'] for r in rows], ['hello', *texts])
        self.assertTrue(all(r['origin'] == 'reply' for r in rows[1:]))
        self.assertEqual(len({r['request_id'] for r in rows}), 1)
        reopened = Chat(self.cfg, self.store, self.budget, model)
        self.assertEqual([without_time(m['content']) for m in reopened.history], ['hello', *texts])
        self.assertEqual(self.budget.totals()[2], 0)

    def test_mixed_tools_continue_and_final_duplicate_is_not_displayed_or_saved(self):
        first = self.message([self.tool_call('send_message', '{"text":"先看一下。"}', 'say'),
                              self.tool_call('read_text_file', '{"path":"lab/a.md"}', 'read')])
        model = Mock(side_effect=[(first, 100, 30, 0), (self.message(content='先看一下。'), 120, 20, 0)])
        tools = Mock()
        tools.capability_event = None
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.invoke.return_value = ('fictional lab', '成功', 'lab/a.md')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        run_chat(chat, Mock(side_effect=['read', '/quit']), output.append)
        self.assertEqual(model.call_count, 2)
        tools.invoke.assert_called_once()
        self.assertEqual(output.count('Peter: 先看一下。'), 1)
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl')], ['read', '先看一下。'])
        self.assertEqual([m['role'] for m in model.call_args.args[0][-2:]], ['tool', 'tool'])

    def test_text_written_right_after_messages_is_not_repeated(self):
        # Lan saw every reply followed by a restatement of the same bubbles.
        model = Mock(side_effect=[
            (self.message([self.tool_call('send_message', '{"text":"found it."}', 'one'),
                           self.tool_call('send_message', '{"text":"go to sleep."}', 'two')]), 100, 20, 0),
            (self.message(content='Found it. Go to sleep.'), 120, 20, 0)])
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)
        self.assertEqual(chat.send('hello'), 'go to sleep.')
        self.assertTrue(chat.reply_displayed)
        self.assertNotIn('Peter: Found it. Go to sleep.', output)
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl')],
                         ['hello', 'found it.', 'go to sleep.'])

    def test_mixed_tools_keep_distinct_final_reply(self):
        first = self.message([self.tool_call('send_message', '{"text":"先看一下。"}', 'say'),
                              self.tool_call('read_text_file', '{"path":"lab/a.md"}', 'read')])
        model = Mock(side_effect=[(first, 100, 30, 0),
                                  (self.message(content='我看完了。'), 120, 20, 0)])
        tools = Mock()
        tools.capability_event = None
        tools.tools = [SimpleNamespace(name='read_text_file', description='Read', inputSchema={})]
        tools.invoke.return_value = ('fictional lab', '成功', 'lab/a.md')
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, tools=tools, output=output.append)
        run_chat(chat, Mock(side_effect=['read', '/quit']), output.append)
        self.assertEqual(output.count('Peter: 先看一下。'), 1)
        self.assertEqual(output.count('Peter: 我看完了。'), 1)
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl')],
                         ['read', '先看一下。', '我看完了。'])

    def test_a_lone_message_with_done_false_continues_the_turn(self):
        # Peter can open with one line and explicitly continue with done=false.
        model = Mock(side_effect=[
            (self.message([self.tool_call('send_message', '{"text":"ok. honest answer.","done":false}', 'one')]), 100, 20, 0),
            (self.message([self.tool_call('send_message', '{"text":"it was me, not a bug."}', 'two')]), 120, 20, 0),
            (self.message(content=''), 140, 5, 0)])
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, output=output.append)
        self.assertEqual(chat.send('what happened?'), 'it was me, not a bug.')
        self.assertTrue(chat.reply_displayed)
        self.assertEqual(model.call_count, 2)
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl')],
                         ['what happened?', 'ok. honest answer.', 'it was me, not a bug.'])
        self.assertEqual(self.budget.totals()[2], 0)

    def test_invalid_message_arguments_do_not_send_and_peter_sees_why(self):
        for arguments in ('{bad', '[]', '{"text":" "}', '{"text":7}', '{"text":"hi","path":"x"}'):
            model = Mock(side_effect=[
                (self.message([self.tool_call('send_message', arguments, 'invalid')]), 100, 20, 0),
                (self.message(content='retrying in words'), 120, 20, 0)])
            chat = Chat(self.cfg, self.store, self.budget, model, output=lambda _: None)
            self.assertEqual(chat.send('hello'), 'retrying in words')
            self.assertEqual(chat.sent_messages, [])
            self.assertIn('send_message requires non-empty text', model.call_args.args[0][-1]['content'])

    def test_assistant_first_old_history_is_read_without_rewriting(self):
        self.store.append('test/chat.jsonl', {'role': 'assistant', 'content': 'I can start.'})
        self.store.append('test/chat.jsonl', {'role': 'assistant', 'content': '你好。', 'origin': 'proactive'})
        before = (self.root / 'data/test/chat.jsonl').read_bytes()
        chat = Chat(self.cfg, self.store, self.budget, Mock())
        self.assertEqual([without_time(m['content']) for m in chat.history], ['I can start.', '你好。'])
        self.assertEqual([m['origin'] for m in chat.history_events], ['reply', 'proactive'])
        self.assertEqual((self.root / 'data/test/chat.jsonl').read_bytes(), before)


class NativeFileToolTests(unittest.TestCase):
    def test_native_tools_list_write_append_and_read_without_node(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        store = Store(root / 'data')
        cfg = SimpleNamespace(id='test', user_name='Lan', tools={'enabled': True,
            'folder': 'data/test/workspace', 'max_steps': 6, 'max_result_bytes': 8192})
        manager = FilesystemTools(root, cfg, store)
        with manager:
            (manager.workspace / 'fiction.txt').write_text('fictional', encoding='utf-8')
            result, state, summary = manager.invoke('list_directory',
                {'path': str(manager.workspace)})
            no_prompt = Mock(side_effect=AssertionError('lab should not ask'))
            created, create_state, create_summary = manager.invoke(
                'write_file', {'operation': 'mkdir', 'path': 'lab/research'}, no_prompt)
            self.assertEqual(create_state, '成功',
                f'create_directory returned {create_state}: {created}; '
                f'lab={manager.lab!r}; startup_notice={manager.startup_notice!r}; '
                f'summary={create_summary!r}')
            self.assertEqual(manager.invoke('write_file',
                {'path': 'lab/research/v1.md', 'content': 'original'}, no_prompt)[1], '成功')
            self.assertEqual(manager.invoke('write_file', {'operation': 'append', 'path': 'lab/research/v1.md', 'content': '\naddition'}, no_prompt)[1], '成功')
            read, read_state, _ = manager.invoke('read_text_file', {'path': 'lab/research/v1.md'})
            self.assertEqual(read_state, '成功')
            self.assertEqual(read, 'original\naddition')
            # Ticket 133: Peter may rewrite his own lab file; the program keeps the previous version.
            self.assertEqual(manager.invoke('write_file',
                {'path': 'lab/research/v1.md', 'content': 'rewritten'}, no_prompt)[1], '成功')
            self.assertEqual(manager.invoke('read_text_file', {'path': 'lab/research/v1.md'})[0], 'rewritten')
            missing, missing_state, _ = manager.invoke('read_text_file', {'path': 'lab/research/missing.md'})
            self.assertEqual(missing_state, '出错')
            self.assertIn('File not found', missing)
            retired, retired_state, _ = manager.invoke('move_file',
                {'source': 'lab/research/v1.md', 'destination': 'lab/research/wrong.md'})
            self.assertEqual(retired_state, '被拒绝')
            self.assertIn('not authorized', retired)
            self.assertFalse((manager.workspace / 'lab/research/wrong.md').exists())

        self.assertEqual((state, summary), ('成功', '.'))
        self.assertIn('fiction.txt', result)


if __name__ == '__main__':
    unittest.main()
