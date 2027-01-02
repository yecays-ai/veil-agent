import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from veil.chat import tool_dispatch as chat_dispatch
from veil.chat import tool_schemas as chat_tools
from veil.chat.request_context import model_tool_result, raw_tool_call_text_format
from veil.core.veil_agent import Budget, Character, Chat, Store
from veil.tools.recorded_tools import recorded_tool_name
from veil.tools.tool_access import LOCAL_TOOL_POLICIES, tool_policy


class ToolNameTests(unittest.TestCase):
    def test_renamed_tool_descriptions_load_edit_and_reset_old_files(self):
        import tempfile
        from pathlib import Path

        from veil import prompts
        from veil.prompts.store import PromptStore

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            legacy = root / 'legacy'
            legacy.mkdir()
            (legacy / 'tool.beg_lan.md').write_text('Owner instructions', encoding='utf-8')
            text = PromptStore(prompts.DEFAULTS, root / 'current', legacy_dir=legacy)
            self.assertFalse((legacy / 'tool.beg_lan.md').exists())
            self.assertTrue((root / 'current' / 'tool.request_approval.md').is_file())
            self.assertEqual(text.tool_overrides()['request_approval'], 'Owner instructions')
            text.save_tool('request_approval', 'Updated instructions')
            self.assertEqual(text.tool_overrides()['request_approval'], 'Updated instructions')
            text.reset_tool('request_approval')
            self.assertNotIn('request_approval', text.tool_overrides())

    def test_capability_history_uses_my_log_in_model_requests_and_historical_receipts(self):
        import tempfile
        from contextlib import ExitStack
        from pathlib import Path
        from unittest.mock import patch

        from tests.chat_fixture import (
            _call,
            _model_script,
            _text_message,
            tool_response,
            write_character,
        )
        from veil import prompts
        from veil.core.capability_state import record_capability_change
        from veil.prompts.store import PromptStore
        from veil.tools.recorded_tools import recorded_target
        from veil.tools.tools_agent import FilesystemTools, open_tool_services

        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            root = Path(folder)
            cfg = write_character(root, input_tokens=16384,
                                  config='[tools]\nenabled = true\nmax_steps = 4\n[windows_interaction]\nenabled = true')
            store = Store(root / 'data')
            directory, *_ = open_tool_services(stack, FilesystemTools(root, cfg, store), None, None, None)
            record_capability_change(store.root / 'test/capabilities.json', 'Fictional preview enabled.')
            overrides = PromptStore(prompts.DEFAULTS, root / 'overrides')
            retired = {'patch_notes', 'capability_history'}
            for name in retired:
                overrides.save_tool(name, 'Retired capability-only description.')
            model, sent = _model_script(
                tool_response([_call('patch_notes', {}, 'retired'),
                               _call('my_log', {'view': 'capabilities'}, 'current')]),
                _text_message('Done.'),
            )
            chat = Chat(cfg, store, Budget(store), model, tools=directory, output=lambda *_: None)
            stack.callback(chat.mcp_services.close)
            with patch('veil.chat.tool_schemas.prompts.tool_overrides', side_effect=lambda *_a, **_k: overrides.tool_overrides()):
                self.assertEqual(chat.send('What changed in your capabilities?'), 'Done.')
            for _, offered in sent:
                functions = {tool['function']['name']: tool['function'] for tool in offered}
                self.assertTrue(retired.isdisjoint(functions))
                self.assertTrue({'scout_apps', 'scout_icons', 'restore_icons', 'read_multiple_files',
                                 'search_files', 'append_file'}.isdisjoint(functions))
                log = functions['my_log']
                self.assertIn('capabilities', log['parameters']['properties']['view']['enum'])
                self.assertNotIn('Retired capability-only description.', log['description'])
            replies = {message['tool_call_id']: message['content'] for message in sent[-1][0] if message['role'] == 'tool'}
            self.assertIn('not offered', replies['retired'])
            self.assertIn('Fictional preview enabled.', replies['current'])
            for name in retired:
                row = {'tool': name, 'path': 'capability_history'}
                self.assertEqual(recorded_tool_name(row), 'my_log')
                self.assertEqual(recorded_target(row, row['path']), '')
                self.assertEqual(row['tool'], name)

    def test_retired_media_tool_is_not_offered_or_authorized(self):
        self.assertNotIn('windows_now_playing', LOCAL_TOOL_POLICIES)
        self.assertEqual(tool_policy('windows_now_playing'), 'deny')

    def test_real_mcp_name_is_executed_through_the_existing_mcp_permission_entry(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as directory:
            store = Store(Path(directory) / 'data')
            cfg = Character('fixture', 'Fixture', 'fictional persona', 2, 100,
                            {'model': 'fake', 'max_input_tokens': 8000}, 'fake',
                            tools={'enabled': True, 'max_steps': 4})
            manager = SimpleNamespace(begin_request=lambda autonomy=False: None, tools=[], description='Fictional tools.', capability_event=None,
                                      enabled=True)
            chat = Chat(cfg, store, Budget(store), Mock(), tools=manager, output=lambda *_: None)
            mcp_schema = {'type': 'function', 'function': {'name': 'mcp__veil_github__github_read',
                'description': 'Public read-only GitHub access.', 'parameters': {'type': 'object'}}}
            invoke = Mock(return_value=('fictional repository data', '成功', 'github_read'))
            chat.mcp_services = SimpleNamespace(
                schemas=lambda **_kwargs: [mcp_schema], permission_for=lambda _name: 'mcp_read',
                needs_checkpoint=lambda *_: False, invoke=invoke)
            schemas = chat_tools.tool_schemas(chat)
            self.assertIn('mcp__veil_github__github_read', {row['function']['name'] for row in schemas})
            call = SimpleNamespace(id='mcp-call', function=SimpleNamespace(
                name='mcp__veil_github__github_read', arguments='{}'))
            execution = chat_dispatch._execute_tool_call(chat, call, 'request', 'mcp-call', True, schemas)
            self.assertEqual(execution.state, '成功')
            self.assertEqual(invoke.call_args.args[0], 'mcp__veil_github__github_read')
            self.assertEqual(invoke.call_args.args[1], {})
            self.assertIn('<untrusted_mcp>', model_tool_result(call.function.name, execution.result, execution.state))
            chat.mcp_services.schemas = lambda **_kwargs: [{'type': 'function', 'function': {
                'name': 'mcp__other__github_read', 'description': 'Other service.',
                'parameters': {'type': 'object'}}}]
            refreshed = chat_tools.tool_schemas(chat)
            self.assertEqual(chat_dispatch._execute_tool_call(chat, call, 'request', 'new', True, refreshed).state, '被拒绝')
            invoke.assert_called_once()
            self.assertEqual(chat_dispatch._execute_tool_call(chat, call, 'request', 'old', True, schemas).state, '成功')
            self.assertEqual(invoke.call_args.args[0], call.function.name)

    def test_real_name_dispatch_and_permission_revocation_share_the_directory(self):
        import tempfile
        from pathlib import Path

        from veil.tools.tool_access import ToolBinding, ToolDirectory

        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / 'data')
            cfg = Character('fixture', 'Fixture', 'fictional persona', 2, 100,
                            {'model': 'fake', 'max_input_tokens': 8000}, 'fake',
                            tools={'enabled': True, 'max_steps': 4})
            allowed = {'eye_window'}
            schema = SimpleNamespace(name='eye_window', description='Read the foreground window.',
                                     inputSchema={'type': 'object', 'properties': {}, 'required': []})
            execute = Mock(return_value=('Fictional window.', '成功', 'eye_window'))
            manager = ToolDirectory([ToolBinding(lambda: [schema] if schema.name in allowed else [],
                                                        execute, lambda *_: 'window')])
            chat = Chat(cfg, store, Budget(store), Mock(), tools=manager, output=lambda *_: None)
            self.addCleanup(chat.mcp_services.close)
            offered = chat_tools.tool_schemas(chat)
            self.assertIn('eye_window', {row['function']['name'] for row in offered})
            self.assertNotIn('windows_foreground', {row['function']['name'] for row in offered})
            for name, expected in (('eye_window', '成功'), ('peek_screen', '被拒绝'), ('windows_foreground', '被拒绝')):
                call = SimpleNamespace(id=name, function=SimpleNamespace(name=name, arguments='{"view":"foreground"}'))
                result = chat_dispatch._execute_tool_call(chat, call, 'request', name, False, offered)
                self.assertEqual(result.state, expected)
            self.assertEqual(execute.call_count, 1)
            self.assertEqual(execute.call_args.args[:3], ('eye_window', {'view': 'foreground'}, chat.approval))
            self.assertTrue(callable(execute.call_args.args[3]))
            allowed.clear()
            self.assertEqual(manager.tools, [])
            stale = SimpleNamespace(id='stale', function=SimpleNamespace(name='eye_window', arguments='{}'))
            result = chat_dispatch._execute_tool_call(chat, stale, 'request', 'stale', False, offered)
            self.assertEqual(result.state, '被拒绝')
            self.assertEqual(execute.call_count, 1)

    def test_directory_looks_up_the_live_winner_without_building_the_catalog(self):
        from veil.tools.tool_access import ToolBinding, ToolDirectory

        def schema(name, label):
            return SimpleNamespace(name=name, description=label, inputSchema={})

        first = schema('rabbit_hole', 'first')
        winner = schema('rabbit_hole', 'last')
        other = schema('skim_page', 'other')
        before = Mock(return_value=[first, other])
        after = Mock(return_value=[winner])
        entry = Mock(return_value=('ok', '成功', 'last'))
        directory = ToolDirectory([ToolBinding(before, Mock(), lambda *_: 'first'),
                                   ToolBinding(after, entry, lambda *_: 'last')])
        self.assertEqual(directory.tools, [winner, other])
        before.reset_mock()
        self.assertEqual(directory.preview_summary('rabbit_hole', {}), 'last')
        self.assertEqual(directory.invoke('rabbit_hole', {})[2], 'last')
        before.assert_not_called()
        after.return_value = []
        self.assertEqual(directory.preview_summary('rabbit_hole', {}), 'first')
        before.return_value = [other]
        self.assertEqual(directory.invoke('rabbit_hole', {})[1], '被拒绝')
        entry.assert_called_once()

    def test_legacy_receipt_names_read_but_are_not_offered(self):
        self.assertEqual(recorded_tool_name({'tool': 'send_message'}), 'bubble_up')
        self.assertEqual(recorded_tool_name({'tool': 'scribble', 'canonical_name': 'write_file'}), 'scribble')
        self.assertEqual(recorded_tool_name({'tool': 'mcp__other__search'}), 'mcp__other__search')
        self.assertEqual(raw_tool_call_text_format('bubble_up(text="hello")'), 'send_message_arguments')
        self.assertIsNone(raw_tool_call_text_format('Peter mentioned bubble_up casually.'))

    def test_old_side_effect_receipt_blocks_new_real_name_after_restart(self):
        import json
        import tempfile
        from pathlib import Path

        from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
        from veil.core.facts import tool_arguments_hash
        from veil.tools.tool_facts import replay_receipt
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'data')
            checkpoint = InvestigationCheckpoint(store, 'fixture')
            args = {'path': 'thing.txt', 'content': 'fictional'}
            checkpoint.record('save file', 'earlier', 'write_file', args, '成功', 'thing.txt', 'ok',
                              side_effect=True)
            reopened = InvestigationCheckpoint(store, 'fixture')
            self.assertIsNotNone(reopened.resume_guard('scribble', args))
            row = {'tool':'write_file','state':'成功','arguments_hash':tool_arguments_hash(json.dumps(args))}
            self.assertIsNotNone(replay_receipt([(row, False)], 'scribble', row['arguments_hash'], recovering=True))
            self.assertIsNone(reopened.resume_guard('scribble', {**args, 'content': 'different'}))

    def test_old_receipts_project_once_with_current_name_and_keep_visible_screen_text(self):
        from veil.interaction import visible_tool_timeline
        from veil.tools.tool_activity import recent_tool_facts_context
        rows = [
            {'tool': 'send_message', 'path': 'send_message', 'state': '成功'},
            {'tool': 'read_the_notes', 'canonical_name': 'read_text_file', 'path': 'read_text_file', 'state': '成功'},
            {'tool': 'screen_pop', 'call_id': 'pop', 'screen_pop_event': 'shown',
             'screen_pop_text': 'fictional message', 'state': '成功', 'time': '2026-01-02T00:00:00+00:00'},
        ]
        facts = recent_tool_facts_context(rows)
        self.assertEqual(facts.count('read_notes'), 1)
        self.assertNotIn('read_the_notes', facts)
        self.assertNotIn('read_text_file', facts)
        self.assertNotIn('send_message', facts)
        self.assertNotIn('bubble_up', facts)
        self.assertNotIn('ambush_screen', facts)
        self.assertIn('fictional message', visible_tool_timeline(rows, '2026-01-01T00:00:00+00:00')[0]['content'])

    def test_historical_activity_projects_current_name_without_mutating_receipt(self):
        from veil.core.facts import _activity_summary, activity_view
        row = {'started_at': '2026-01-01T00:00:00+00:00', 'decision': '', 'reason': '',
               'result': '完成', 'result_reason': '', 'current_focus': '', 'next_step': '',
               'lab_files_changed': [], 'tools': [
                   {'tool': 'write_file', 'path': 'write_file', 'state': '被拒绝'},
                   {'tool': 'screen_pop', 'path': 'example', 'state': '成功'}]}
        view = activity_view(row)
        self.assertEqual(view['tools'][0]['tool'], 'scribble')
        self.assertEqual(view['tools'][0]['path'], 'scribble')
        self.assertEqual(view['tools'][1]['tool'], 'ambush_screen')
        self.assertEqual(view['result_reason'], '')
        summary = _activity_summary(row)
        self.assertIn({'tool': 'scribble', 'path': 'scribble', 'state': 'rejected'}, summary['tool_actions'])
        self.assertNotIn('write_file', str(summary))
        self.assertNotIn('screen_pop', str(summary))
        self.assertEqual(row['tools'][0]['tool'], 'write_file')

    def test_tool_results_keep_existing_data_and_untrusted_content_handling(self):
        self.assertEqual(model_tool_result('read_notes', '真实文件内容', '成功'), '真实文件内容')


if __name__ == '__main__':
    unittest.main()
