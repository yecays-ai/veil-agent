from veil.chat import tool_dispatch as chat_dispatch, tool_schemas as chat_tools
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from veil.tools.tool_aliases import alias_system_messages, alias_tool_schemas, validate_tool_aliases
from veil.tools.tool_access import LOCAL_TOOL_POLICIES, tool_policy
from veil.chat.request_context import raw_tool_call_text_format
from veil.chat.request_context import model_tool_result
from veil.core.veil_agent import Budget, Chat, Character, Store


class ToolAliasTests(unittest.TestCase):
    def test_alias_validation_rejects_duplicates_and_name_collisions(self):
        with self.assertRaises(ValueError):
            validate_tool_aliases({'read_text_file': 'read_notes', 'write_file': 'read_notes'})
        with self.assertRaises(ValueError):
            validate_tool_aliases({'read_text_file': 'write_file', 'write_file': 'read_notes'})
        with self.assertRaises(ValueError):
            validate_tool_aliases({'read text': 'read_notes'})

    def test_retired_media_tool_is_not_offered_or_authorized(self):
        self.assertNotIn('windows_now_playing', LOCAL_TOOL_POLICIES)
        self.assertEqual(tool_policy('windows_now_playing'), 'deny')

    def test_schema_aliasing_changes_name_and_cross_references_without_mutating_source(self):
        schemas = [{'type': 'function', 'function': {
            'name': 'windows_foreground',
            'description': 'Read windows_foreground, then pass its ID to windows_observe.',
            'parameters': {'type': 'object', 'properties': {
                'id': {'type': 'string', 'description': 'From windows_foreground.'}}}}},
            {'type': 'function', 'function': {'name': 'windows_observe', 'description': 'Read.',
                                              'parameters': {'type': 'object'}}}]
        result, active = alias_tool_schemas(schemas, {'windows_foreground': 'peek_screen'})
        self.assertEqual(result[0]['function']['name'], 'peek_screen')
        self.assertIn('peek_screen', result[0]['function']['description'])
        self.assertIn('windows_observe', result[0]['function']['description'])
        self.assertIn('peek_screen', result[0]['function']['parameters']['properties']['id']['description'])
        self.assertEqual(schemas[0]['function']['name'], 'windows_foreground')
        self.assertEqual(active, {'windows_foreground': 'peek_screen'})

    def test_duplicate_mcp_short_names_fall_back_to_service_qualified_name(self):
        schemas, active = alias_tool_schemas([
            {'type': 'function', 'function': {'name': 'mcp__one__github_read',
             'description': 'Read github_read.', 'parameters': {'type': 'object'}}},
            {'type': 'function', 'function': {'name': 'mcp__two__github_read',
             'description': 'Read github_read.', 'parameters': {'type': 'object'}}},
        ], {'github_read': 'snoop_github'})
        self.assertEqual([s['function']['name'] for s in schemas], ['snoop_github', 'mcp__two__github_read'])
        self.assertEqual(active, {'mcp__one__github_read': 'snoop_github'})
        self.assertIn('snoop_github', schemas[0]['function']['description'])
        self.assertIn('github_read', schemas[1]['function']['description'])
        self.assertNotIn('snoop_github', schemas[1]['function']['description'])

    def test_schema_only_rewrites_descriptions_and_respects_function_name_boundary(self):
        source = [{'type': 'function', 'function': {
            'name': 'foo', 'description': 'Use foo and foo-bar.',
            'parameters': {'type': 'object', 'properties': {'kind': {
                'type': 'string', 'description': 'Calls foo.', 'enum': ['foo'], 'default': 'foo'},
                '$ref': '#/$defs/foo'}}}}]
        result, _ = alias_tool_schemas(source, {'foo': 'bar'})
        self.assertEqual(result[0]['function']['description'], 'Use bar and foo-bar.')
        prop = result[0]['function']['parameters']['properties']['kind']
        # The schema's own tool name still follows the alias even when the same word is an enum value.
        self.assertEqual(prop['description'], 'Calls bar.')
        self.assertEqual(prop['enum'], ['foo'])
        self.assertEqual(prop['default'], 'foo')
        self.assertEqual(result[0]['function']['parameters']['properties']['$ref'], '#/$defs/foo')

    def test_group_name_in_an_enum_keeps_its_own_wording(self):
        source = [{'type': 'function', 'function': {
            'name': 'expand_capability',
            'description': 'Groups: xiaohongshu, web; xiaohongshu is here.',
            'parameters': {'type': 'object', 'properties': {
                'groups': {'type': 'array', 'items': {'type': 'string',
                                                       'enum': ['xiaohongshu', 'web']}}}}}}]
        result, _ = alias_tool_schemas(source, {'xiaohongshu': 'touch_cyber_grass'})
        description = result[0]['function']['description']
        self.assertIn('xiaohongshu', description)
        self.assertNotIn('touch_cyber_grass', description)

    def test_protected_group_names_stay_verbatim_in_system_messages(self):
        messages = [{'role': 'system', 'content': 'persona'},
                    {'role': 'system', 'content': 'Capability update: xiaohongshu is a group you open by name.'}]
        result = alias_system_messages(messages, {'xiaohongshu': 'touch_cyber_grass'}, ('xiaohongshu',))
        self.assertIn('xiaohongshu is a group', result[1]['content'])
        self.assertNotIn('touch_cyber_grass', result[1]['content'])

    def test_mcp_alias_is_executed_through_the_existing_mcp_permission_entry(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as directory:
            store = Store(Path(directory) / 'data')
            cfg = Character('fixture', 'Fixture', 'fictional persona', 2, 100,
                            {'model': 'fake', 'max_input_tokens': 8000}, 'fake',
                            tools={'enabled': True, 'max_steps': 4},
                            tool_aliases={'github_read': 'snoop_github'})
            manager = SimpleNamespace(begin_request=lambda autonomy=False: None, tools=[], description='Fictional tools.', capability_event=None,
                                      enabled=True)
            chat = Chat(cfg, store, Budget(store), Mock(), tools=manager, output=lambda *_: None)
            from veil.tools.tool_aliases import canonical_tool_name
            self.assertEqual(canonical_tool_name(chat.tool_aliases, 'snoop_github'), 'github_read')
            mcp_schema = {'type': 'function', 'function': {'name': 'mcp__veil_github__github_read',
                'description': 'Public read-only GitHub access.', 'parameters': {'type': 'object'}}}
            invoke = Mock(return_value=('fictional repository data', '成功', 'github_read'))
            chat.mcp_services = SimpleNamespace(
                schemas=lambda **_kwargs: [mcp_schema], permission_for=lambda _name: 'mcp_read',
                needs_checkpoint=lambda *_: False, invoke=invoke)
            schemas = chat_tools.tool_schemas(chat)
            self.assertIn('snoop_github', {row['function']['name'] for row in schemas})
            call = SimpleNamespace(id='mcp-call', function=SimpleNamespace(
                name='snoop_github', arguments='{}'))
            execution = chat_dispatch._execute_tool_call(chat, call, 'request', 'mcp-call', True, schemas)
            self.assertEqual(execution.state, '成功')
            self.assertEqual(invoke.call_args.args[0], 'mcp__veil_github__github_read')
            self.assertEqual(invoke.call_args.args[1], {})
            canonical = chat_tools._resolve_tool_name(chat, 'snoop_github', schemas)
            self.assertEqual(model_tool_result(canonical, 'external content', '成功'),
                             model_tool_result('mcp__veil_github__github_read', 'external content', '成功'))
            self.assertIn('<untrusted_mcp>', model_tool_result(canonical, 'external content', '成功'))
            # Reconfiguring tools after this schema was offered must not retarget
            # the in-flight alias to another service with the same short name.
            chat.mcp_services.schemas = lambda **_kwargs: [{'type': 'function', 'function': {
                'name': 'mcp__other__github_read', 'description': 'Other service.',
                'parameters': {'type': 'object'}}}]
            chat_tools.tool_schemas(chat)
            self.assertEqual(chat_tools._resolve_tool_name(chat, 'snoop_github', schemas),
                             'mcp__veil_github__github_read')

    def test_program_tool_references_change_but_persona_and_chat_history_do_not(self):
        messages = [
            {'role': 'system', 'content': 'Persona mentions send_message.'},
            {'role': 'system', 'content': 'Use send_message when you want to reply.'},
            {'role': 'assistant', 'content': 'Lan said send_message yesterday.'},
        ]
        result = alias_system_messages(messages, {'send_message': 'bubble_up'})
        self.assertEqual(result[0]['content'], messages[0]['content'])
        self.assertEqual(result[1]['content'], 'Use bubble_up when you want to reply.')
        from veil.tools.tool_aliases import _replace_tool_references
        self.assertEqual(_replace_tool_references('Open lab/read_text_file.txt and read_text_file.',
                                                  {'read_text_file': 'read_the_notes'}),
                         'Open lab/read_text_file.txt and read_the_notes.')
        self.assertIs(result[2], messages[2])

    def test_chat_alias_dispatch_and_permission_revocation_share_the_directory(self):
        import tempfile
        from pathlib import Path
        from veil.tools.tool_access import ToolBinding, ToolDirectory

        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / 'data')
            cfg = Character('fixture', 'Fixture', 'fictional persona', 2, 100,
                            {'model': 'fake', 'max_input_tokens': 8000}, 'fake',
                            tools={'enabled': True, 'max_steps': 4},
                            tool_aliases={'windows_foreground': 'peek_screen'})
            allowed = {'windows_foreground'}
            schema = SimpleNamespace(name='windows_foreground', description='Read the foreground window.',
                                     inputSchema={'type': 'object', 'properties': {}, 'required': []})
            execute = Mock(return_value=('Fictional window.', '成功', 'windows_foreground'))
            manager = ToolDirectory([ToolBinding(lambda: [schema] if schema.name in allowed else [],
                                                        execute, lambda *_: 'window')])
            chat = Chat(cfg, store, Budget(store), Mock(), tools=manager, output=lambda *_: None)
            self.addCleanup(chat.mcp_services.close)
            offered = chat_tools.tool_schemas(chat)
            self.assertIn('peek_screen', {row['function']['name'] for row in offered})
            self.assertNotIn('windows_foreground', {row['function']['name'] for row in offered})
            for name, expected in (('peek_screen', '成功'), ('windows_foreground', '被拒绝')):
                call = SimpleNamespace(id=name, function=SimpleNamespace(name=name, arguments='{}'))
                result = chat_dispatch._execute_tool_call(chat, call, 'request', name, False, offered)
                self.assertEqual(result.state, expected)
            self.assertEqual(execute.call_count, 1)
            self.assertEqual(execute.call_args.args[:3], ('windows_foreground', {}, chat.approval))
            self.assertTrue(callable(execute.call_args.args[3]))
            allowed.clear()
            self.assertEqual(manager.tools, [])
            stale = SimpleNamespace(id='stale', function=SimpleNamespace(name='peek_screen', arguments='{}'))
            result = chat_dispatch._execute_tool_call(chat, stale, 'request', 'stale', False, offered)
            self.assertEqual(result.state, '被拒绝')
            self.assertEqual(execute.call_count, 1)

    def test_directory_looks_up_the_live_winner_without_building_the_catalog(self):
        from veil.tools.tool_access import ToolBinding, ToolDirectory

        def schema(name, label):
            return SimpleNamespace(name=name, description=label, inputSchema={})

        first = schema('web_search', 'first')
        winner = schema('web_search', 'last')
        other = schema('web_fetch', 'other')
        before = Mock(return_value=[first, other])
        after = Mock(return_value=[winner])
        entry = Mock(return_value=('ok', '成功', 'last'))
        directory = ToolDirectory([ToolBinding(before, Mock(), lambda *_: 'first'),
                                   ToolBinding(after, entry, lambda *_: 'last')])
        self.assertEqual(directory.tools, [winner, other])
        before.reset_mock()
        self.assertEqual(directory.preview_summary('web_search', {}), 'last')
        self.assertEqual(directory.invoke('web_search', {})[2], 'last')
        before.assert_not_called()
        after.return_value = []
        self.assertEqual(directory.preview_summary('web_search', {}), 'first')
        before.return_value = [other]
        self.assertEqual(directory.invoke('web_search', {})[1], '被拒绝')
        entry.assert_called_once()

    def test_raw_message_call_guard_accepts_selected_alias(self):
        self.assertEqual(raw_tool_call_text_format('bubble_up(text="hello")',
                                                   {'send_message': 'bubble_up'}),
                         'send_message_arguments')
        self.assertIsNone(raw_tool_call_text_format('Peter said bubble_up casually.',
                                                    {'send_message': 'bubble_up'}))
        self.assertIsNone(raw_tool_call_text_format('Peter said bubble_up(text="hello")',
                                                    {'send_message': 'bubble_up'}))
        self.assertEqual(raw_tool_call_text_format(
            'Here is the call:\nbubble_up(text="hello")', {'send_message': 'bubble_up'}),
            'send_message_arguments')

    def test_alias_results_keep_existing_data_and_untrusted_content_handling(self):
        self.assertEqual(model_tool_result('read_text_file', '真实文件内容', '成功'), '真实文件内容')


if __name__ == '__main__':
    unittest.main()
