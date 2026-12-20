from veil.chat import tool_schemas as chat_tools
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.tools.tool_groups import CHAT_WARM_REQUESTS, group_of
from veil.core.agent_types import UserError
from veil.core.veil_agent import Budget, Chat, Store, load_character


def tool(name):
    return SimpleNamespace(name=name, description=f'{name} tool.', inputSchema={'type': 'object', 'properties': {}})


class ToolGroupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / 'characters' / 'test').mkdir(parents=True)
        (root / 'persona').mkdir()
        (root / 'persona' / 'test.md').write_text('Fictional test persona', encoding='utf-8')
        (root / 'characters' / 'test' / 'character.toml').write_text('''name = "Test"
provider = "fake"
persona = "persona/test.md"
max_output_tokens = 50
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
max_steps = 4
tool_groups = ["web", "github"]
''', encoding='utf-8')
        self.cfg = load_character(root, 'test')
        store = Store(root / 'data')
        self.tools = SimpleNamespace(
            tools=[tool('read_text_file'), tool('web_search')],
            capability_event=None, capability_event_model=None, description='Tools. ',
            preview_summary=Mock(return_value='x'), invoke=Mock(return_value=('ok', '成功', 'x')))
        self.chat = Chat(self.cfg, store, Budget(store), Mock(), tools=self.tools, output=lambda *_: None)
        self.addCleanup(self.chat.mcp_services.close)
        schemas = patch.object(self.chat.mcp_services, 'schemas', return_value=[{
            'type': 'function',
            'function': {'name': 'mcp__github__github_read', 'description': 'Read fixture GitHub',
                         'parameters': {'type': 'object', 'properties': {}}},
        }])
        schemas.start()
        self.addCleanup(schemas.stop)

    def names(self):
        return {schema['function']['name'] for schema in chat_tools.tool_schemas(self.chat)}

    def test_external_mcp_groups_match_their_product_surfaces(self):
        for name, group in {
            'mcp__xiaohongshu__xiaohongshu': 'xiaohongshu',
            'mcp__galatea_garden__get_thread': 'garden_forum',
            'mcp__galatea_garden__nostos_status': 'garden_play',
            'mcp__galatea_garden__join_game': 'garden_games',
            'mcp__galatea_garden__get_chat_messages': 'garden_games',
            'mcp__galatea_garden__review_drift_bottles': 'garden_more',
            'mcp__galatea_bottle__send_drift_bottle': 'garden_more',
            'mcp__nowhere__walk': 'nowhere',
        }.items():
            self.assertEqual(group_of(name), group, name)

    def test_print_note_is_offered_without_opening_the_rest_of_the_printer(self):
        self.chat.tool_groups = ('other',)
        printer = [{'type': 'function', 'function': {'name': name, 'description': 'Test printer tool',
                                                   'parameters': {'type': 'object', 'properties': {}}}}
                   for name in ('mcp__printer__print_note', 'mcp__printer__preview_image')]
        with patch.object(self.chat.mcp_services, 'schemas', return_value=printer):
            schemas = {s['function']['name']: s['function'] for s in chat_tools.tool_schemas(self.chat)}
        self.assertIn('mcp__printer__print_note', schemas)
        self.assertNotIn('mcp__printer__preview_image', schemas)
        self.assertNotIn('printing a note', schemas['expand_capability']['description'])

    def test_subagent_is_available_on_demand_without_old_delegate(self):
        from veil.tools.tools_agent import FilesystemTools
        root = Path(self.tmp.name)
        store = Store(root / 'data')
        self.cfg.tools['tool_groups'] = ('lab',)
        self.cfg.tools['host_execution'] = True
        chat = Chat(self.cfg, store, Budget(store), Mock(), tools=FilesystemTools(root, self.cfg, store))
        chat.host_turn.owner_host_turn = True
        names = lambda: {item['function']['name'] for item in chat_tools.tool_schemas(chat)}
        self.assertNotIn('subagent', names())
        self.assertIn('subagent', chat_tools.expand_capability(chat, '{"groups":["lab"]}')[0])
        self.assertIn('subagent', names())
        self.assertNotIn('delegate', names())
        chat.tool_groups = ('web', 'github')
        # Discovery no longer depends on the Lab group existing in role config.
        self.assertIn('subagent', names())
        chat.tool_groups = ('lab',)
        chat.cfg.tools['enabled'] = False
        self.assertNotIn('subagent', names())
        _, state, _ = chat_tools._invoke_subagent_tool(chat, {'action': 'start', 'task': 'Inspect'}, autonomy=False)
        self.assertEqual(state, '被拒绝')

    def test_model_expands_groups_through_dispatch_without_unlocking_other_tools(self):
        def group_schema():
            return next(s['function'] for s in chat_tools.tool_schemas(self.chat) if s['function']['name'] == 'expand_capability')

        def groups():
            return group_schema()['parameters']['properties']['groups']['items']['enum']

        self.assertIn('read_text_file', self.names())
        self.assertNotIn('web_search', self.names())
        self.assertNotIn('mcp__github__github_read', self.names())
        self.assertEqual(groups(), ['web', 'github'])
        self.assertIn('web (', group_schema()['description'])

        def dispatch(name, arguments, step):
            call = SimpleNamespace(id=f'c{step}', function=SimpleNamespace(
                name=name, arguments=json.dumps(arguments)))
            return chat_tools._execute_tool_call(self.chat, call, 'req', f'step:{step}', False, chat_tools.tool_schemas(self.chat))

        self.assertEqual(dispatch('expand_capability', {'groups': ['web']}, 0).state, '成功')
        self.assertIn('web_search', self.names())
        self.assertNotIn('mcp__github__github_read', self.names())
        self.assertEqual(dispatch('mcp__github__github_read', {}, 1).state, '被拒绝')
        self.tools.invoke.assert_not_called()
        self.assertEqual(groups(), ['github'])
        self.assertEqual(dispatch('expand_capability', {'groups': ['github']}, 2).state, '成功')
        self.assertNotIn('expand_capability', self.names())
        self.assertIn('mcp__github__github_read', self.names())
        self.assertNotIn('github_read', self.names())

    def test_bad_expand_requests_are_rejected(self):
        for arguments in ('{}', '{"groups": []}', '{"groups": ["lab"]}', '{"groups": [1]}',
                          '{"groups": ["web"], "extra": 1}', '[]'):
            result, state, _ = chat_tools.expand_capability(self.chat, arguments)
            self.assertEqual(state, '被拒绝', arguments)
        self.assertNotIn('web_search', self.names())

    def test_chat_groups_age_out_and_a_wake_starts_closed(self):
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['web']}))
        for _ in range(CHAT_WARM_REQUESTS):
            chat_tools._tick_expanded_groups(self.chat, False)
            self.assertIn('web_search', self.names())
        chat_tools._tick_expanded_groups(self.chat, False)
        self.assertNotIn('web_search', self.names())
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['web']}))
        chat_tools._tick_expanded_groups(self.chat, True)
        self.assertNotIn('web_search', self.names())

    def test_a_group_opened_in_a_wake_closes_when_the_next_request_starts(self):
        self.tools.tools.append(tool('web_research'))
        self.chat.turn.autonomy = True
        self.assertNotIn('web_research', self.names())
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['web']}))
        self.assertIn('web_research', self.names())
        self.assertIn('web_research', self.names())  # still open on later steps of the same wake
        chat_tools._tick_expanded_groups(self.chat, False)
        self.assertNotIn('web_research', self.names())
        self.assertIn('web_search', self.names())  # wake lookup does not depend on the open group

    def test_role_without_groups_offers_everything(self):
        store = Store(Path(self.tmp.name) / 'data2')
        cfg = replace(self.cfg, tools={**self.cfg.tools, 'tool_groups': ()})
        chat = Chat(cfg, store, Budget(store), Mock(), tools=self.tools, output=lambda *_: None)
        names = {schema['function']['name'] for schema in chat_tools.tool_schemas(chat)}
        self.assertIn('web_search', names)
        self.assertNotIn('expand_capability', names)

    def test_unknown_group_in_config_is_refused(self):
        root = Path(self.tmp.name)
        path = root / 'characters' / 'test' / 'character.toml'
        path.write_text(path.read_text(encoding='utf-8').replace('["web", "github"]', '["not_a_real_group"]'), encoding='utf-8')
        with self.assertRaises(UserError):
            load_character(root, 'test')


if __name__ == '__main__':
    unittest.main()
