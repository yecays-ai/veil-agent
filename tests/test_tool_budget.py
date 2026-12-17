"""Ticket 357: every tool is registered in one table, rarely used ones are opened on demand, and the text carried
on every request has a ceiling. Fictional tools and a fake model only."""
import importlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.tools.tool_groups import (ALWAYS_ON, BUDGET, GROUP_TOOL_NAMES, OVERSIZE_EXEMPT, SOCIAL_PARTS, effective_group,
                         group_of, groups_named, inventory)
from veil.tools.tool_aliases import alias_tool_schemas
from veil.core.veil_agent import Budget, Chat, Store, load_character

PETER_GROUPS = ('web', 'github', 'desktop_control', 'memory_admin', 'lab', 'self',
                'garden_forum', 'garden_play', 'garden_games', 'garden_more', 'nowhere', 'xiaohongshu', 'other')
# Modules whose tool definitions are plain values in the repository (MCP services define theirs at run time).
SCHEMA_MODULES = ('veil.core.veil_agent', 'veil.core.model_routing', 'veil.chat.tool_schemas', 'veil.brain.memory_native', 'veil.autonomy.long_tasks', 'veil.tools.tools_agent', 'veil.tools.host_execution', 'veil.tools.subagents', 'veil.integrations.browser_tools', 'veil.life.life_records',
                  'veil.tools.host_files', 'veil.integrations.xiaohongshu_tools', 'veil.windows.windows_interaction', 'veil.windows.windows_observer', 'veil.autonomy.thoughts',
                  'veil.chat.chat_search', 'veil.chat.mcp_turn', 'veil.chat.interactions', 'veil.integrations.mcp_services', 'veil.life.virtual_cards',
                  'veil.integrations.web_tools', 'veil.integrations.github_readonly', 'veil.windows.screen_pop', 'veil.life.lab_games', 'veil.life.lab_preview', 'veil.life.lab_python',
                  )


def tool(name, text=''):
    return SimpleNamespace(name=name, description=text or f'{name} tool.',
                           inputSchema={'type': 'object', 'properties': {}})


def schema(name, text='x'):
    return {'type': 'function', 'function': {'name': name, 'description': text,
                                             'parameters': {'type': 'object', 'properties': {}}}}


def repository_schemas():
    found = {}

    def consider(value):
        if isinstance(value, dict) and value.get('type') == 'function' and isinstance(value.get('function'), dict):
            found[value['function']['name']] = value
        elif hasattr(value, 'inputSchema') and isinstance(getattr(value, 'name', None), str):
            found[value.name] = {'type': 'function', 'function': {
                'name': value.name, 'description': getattr(value, 'description', ''),
                'parameters': value.inputSchema}}
        elif isinstance(value, (list, tuple)):
            for item in value:
                consider(item)

    for module in SCHEMA_MODULES:
        for value in list(vars(importlib.import_module(module)).values()):
            consider(value)
    return found


class RegistryTests(unittest.TestCase):
    def test_every_tool_the_program_defines_is_registered(self):
        from veil.tools import tools_agent
        known = (tools_agent.ALLOW | tools_agent.OWN_WORK | tools_agent.LAB_ONLY
                 | tools_agent.NATIVE | tools_agent.AUTONOMY_DIRECT | set(repository_schemas()))
        adapter_inputs = {'xiaohongshu'}  # Only mcp__xiaohongshu__xiaohongshu reaches the model.
        unregistered = sorted(name for name in known - adapter_inputs if group_of(name) == 'other')
        self.assertEqual(unregistered, [], 'add these tools to ALWAYS_ON or a group in tool_groups.py')

    def test_a_tool_sits_in_one_place_only(self):
        grouped = [name for names in GROUP_TOOL_NAMES.values() for name in names]
        self.assertEqual(len(grouped), len(set(grouped)))
        self.assertEqual(ALWAYS_ON & set(grouped), set())

    def test_retired_agent_runtimes_and_file_approval_tools_are_not_registered(self):
        grouped = {name for names in GROUP_TOOL_NAMES.values() for name in names}
        retired = {
            'workbench', 'maintenance', 'delegate',
            'windows_files', 'desktop_list', 'desktop_find_file', 'desktop_read_text_file',
            'desktop_read_image', 'desktop_create_file', 'desktop_move_to_trash',
            'desktop_tidy_apply', 'desktop_tidy_revert',
        }
        self.assertTrue(retired.isdisjoint(ALWAYS_ON | grouped))
        self.assertNotIn('desktop_files', GROUP_TOOL_NAMES)
        self.assertNotIn('build', GROUP_TOOL_NAMES)
        self.assertNotIn('subagent', ALWAYS_ON)
        self.assertIn('subagent', GROUP_TOOL_NAMES['lab'])

    def test_new_tools_and_new_services_are_not_carried_on_every_request(self):
        self.assertEqual(effective_group('brand_new_tool', PETER_GROUPS), 'other')
        self.assertEqual(effective_group('mcp__weather__today', PETER_GROUPS), 'mcp_weather')
        self.assertEqual(effective_group('mcp__galatea_garden__nostos_status', PETER_GROUPS), 'garden_play')
        self.assertIsNone(effective_group('hold', PETER_GROUPS))
        self.assertIsNone(effective_group('long_task_update', PETER_GROUPS))

    def test_the_earlier_grouping_is_one_config_line_away(self):
        before = ('web', 'github', 'social', 'desktop_control')
        for name in ('trace', 'brand_new_tool', 'mcp__weather__today'):
            self.assertIsNone(effective_group(name, before), name)
        for name in ('mcp__xiaohongshu__xiaohongshu', 'mcp__nowhere__walk', 'mcp__galatea_garden__get_thread'):
            self.assertEqual(effective_group(name, before), 'social')
        self.assertIsNone(effective_group('trace', ()))
        self.assertEqual(effective_group('read_image', before), 'desktop_control')

    def test_asking_for_social_still_opens_its_parts(self):
        self.assertEqual(groups_named(['social'], PETER_GROUPS), list(SOCIAL_PARTS))
        self.assertEqual(groups_named(['social'], ('web', 'social')), ['social'])
        self.assertEqual(groups_named(['mcp_weather', 'not_a_real_group'], PETER_GROUPS), ['mcp_weather'])
        self.assertEqual(groups_named(['mcp_weather'], ('web',)), [])


class BudgetTests(unittest.TestCase):
    def test_repository_tools_stay_under_the_per_tool_limit(self):
        sizes = {name: len(json.dumps(value, ensure_ascii=False).encode('utf-8'))
                 for name, value in repository_schemas().items()}
        too_big = {name: size for name, size in sizes.items()
                   if size > BUDGET['tool'] and name not in OVERSIZE_EXEMPT}
        self.assertEqual(too_big, {}, 'shorten the description or split the tool; the exempt list takes no new names')

    def test_repository_tools_carried_on_every_request_fit_the_budget(self):
        rows = inventory(list(repository_schemas().values()), PETER_GROUPS)
        self.assertLessEqual(rows['always_on_bytes'], BUDGET['always_on'])
        self.assertEqual([item for item in rows['over'] if item['kind'] == 'always_on'], [])

    def test_inventory_reports_sizes_groups_and_overruns(self):
        big = 'x' * (BUDGET['group'] + 1)
        schemas, aliases = alias_tool_schemas(
            [schema('hold'), schema('trace'), schema('mcp__weather__today', big)], {'hold': 'keep_this'})
        report = inventory(schemas, PETER_GROUPS, aliases)
        by_tool = {row['tool']: row for row in report['rows']}
        self.assertEqual(by_tool['hold']['name'], 'keep_this')
        self.assertIsNone(by_tool['hold']['group'])
        self.assertEqual(by_tool['trace']['group'], 'memory_admin')
        self.assertEqual(report['always_on_bytes'], by_tool['hold']['bytes'])
        self.assertEqual([(item['kind'], item['group']) for item in report['over']], [('group', 'mcp_weather')])


class ChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / 'characters' / 'test').mkdir(parents=True)
        (root / 'persona').mkdir()
        (root / 'persona' / 'test.md').write_text('Fictional test persona', encoding='utf-8')
        groups = ', '.join(f'"{name}"' for name in PETER_GROUPS)
        (root / 'characters' / 'test' / 'character.toml').write_text(f'''name = "Test"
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
tool_groups = [{groups}]
''', encoding='utf-8')
        self.cfg = load_character(root, 'test')
        store = Store(root / 'data')
        self.tools = SimpleNamespace(
            tools=[tool('read_text_file'), tool('read_image'), tool('hold'), tool('trace')],
            capability_event=None, capability_event_model=None, description='Tools. ',
            preview_summary=Mock(return_value='x'), invoke=Mock(return_value=('ok', '成功', 'x')))
        self.chat = Chat(self.cfg, store, Budget(store), Mock(), tools=self.tools, output=lambda *_: None)
        self.chat.mcp_services = Mock()
        self.chat.mcp_services.schemas.return_value = [
            schema('mcp__galatea_garden__get_thread'), schema('mcp__galatea_garden__nostos_status'),
            schema('mcp__nowhere__walk'), schema('mcp__weather__today')]
        self.chat.mcp_services.has_stateful_services.return_value = False

    def test_retired_desktop_group_does_not_break_upgraded_role(self):
        from veil.core.agent_types import UserError

        root = Path(self.tmp.name)
        file = root / 'characters' / 'test' / 'character.toml'
        old = file.read_text(encoding='utf-8').replace('tool_groups = [', 'tool_groups = ["desktop_files", "build", ')
        file.write_text(old, encoding='utf-8')
        self.assertEqual(load_character(root, 'test').tools['tool_groups'], PETER_GROUPS)

        file.write_text(old.replace('desktop_files', 'unknown_group'), encoding='utf-8')
        with self.assertRaises(UserError):
            load_character(root, 'test')

    def names(self):
        return {item['function']['name'] for item in self.chat.tool_schemas()}

    def test_first_autonomous_request_can_search_and_read_public_pages(self):
        from tests.test_subagents import _call, _text_msg, _tool_msg
        from veil.integrations.web_tools import WebTools
        from veil.tools.tools_agent import FilesystemTools

        root, store = Path(self.tmp.name), self.chat.store
        self.cfg.web = {'enabled': True}
        self.cfg.tool_aliases = {'web_search': 'rabbit_hole', 'web_fetch': 'skim_page'}
        self.cfg.provider['max_input_tokens'] = 16000
        result_url = 'https://example.org/fixture'
        worker = Mock()
        worker.call.return_value = 'Fictional public page excerpt.'
        with patch('veil.integrations.web_tools._fetch_python', return_value='fixture'), \
             patch('veil.integrations.web_tools.DDGS', new=Mock()):
            tools = FilesystemTools(root, self.cfg, store, web_factory=lambda r, c: WebTools(
                r, c, worker_factory=lambda _: worker))
        self.addCleanup(tools.__exit__)
        seen = []
        def model(messages, **kwargs):
            names = {item['function']['name'] for item in kwargs['tools']}
            seen.append(names)
            if len(seen) == 1:
                self.assertTrue({'rabbit_hole', 'skim_page', 'expand_capability'} <= names)
                self.assertTrue({'web_research', 'browser', 'run_command'}.isdisjoint(names))
                reply = _tool_msg([_call('rabbit_hole', {'query': 'fictional example'}, 'search')])
            elif len(seen) == 2:
                self.assertTrue(any(result_url in str(row['content']) for row in messages if row['role'] == 'tool'))
                reply = _tool_msg([_call('skim_page', {'url': result_url}, 'read')])
            else:
                self.assertTrue(any('Fictional public page excerpt.' in str(row['content'])
                                    for row in messages if row['role'] == 'tool'))
                reply = _text_msg('Read it.')
            return reply, 10, 2, 0

        chat = Chat(self.cfg, store, Budget(store), model, tools=tools, output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        with patch.object(tools.web_tools, '_find_results',
                          return_value=([('Fictional result', result_url, 'sample')], None)):
            chat.send('Look up this fictional example.', autonomy=True)
        self.assertEqual(len(seen), 3)
        self.assertEqual(worker.call.call_args.args[1]['url'], result_url)
        chat.autonomy_mode = False
        self.assertTrue({'rabbit_hole', 'skim_page'}.isdisjoint(
            {item['function']['name'] for item in chat.tool_schemas()}))

    def test_work_entry_points_are_visible_on_the_first_model_request(self):
        self.chat.tool_groups = tuple(g for g in PETER_GROUPS if g != 'web')
        self.cfg.provider['max_input_tokens'] = 65536
        direct = {'run_command', 'list_directory', 'read_text_file', 'write_file',
                  'windows_observe'}
        extra = {'browser', 'web_search', 'web_fetch', 'web_research', 'desktop_icons_read', 'read_image',
                 'preview_lab_page'}
        self.tools.tools = [tool(n) for n in sorted(direct | extra)]
        seen = []
        def model(messages, **kwargs):
            seen.append([x['function']['name'] for x in kwargs['tools']])
            return SimpleNamespace(content='ok', tool_calls=[]), 10, 5, 0
        self.chat.model.side_effect = model
        for request in ('hello', 'Count the rows in this CSV'):
            self.chat.send(request)
        self.assertEqual(len(seen), 2)
        for names in seen:
            self.assertEqual(set(names) & (direct | extra), direct)
            self.assertIn('send_message', names)
        self.chat.expand_capability(json.dumps({'groups': ['web', 'lab', 'desktop_control']}))
        self.assertLessEqual(extra, self.names())
        self.assertNotIn('append_file', self.names())

    def test_everyday_tools_stay_and_rare_ones_wait_behind_expand(self):
        names = self.names()
        self.assertLessEqual({'read_text_file', 'hold', 'send_message', 'expand_capability'}, names)
        for hidden in ('read_image', 'trace', 'mcp__galatea_garden__get_thread',
                       'mcp__nowhere__walk', 'mcp__weather__today'):
            self.assertNotIn(hidden, names)
        expand = next(item for item in self.chat.tool_schemas() if item['function']['name'] == 'expand_capability')
        enum = expand['function']['parameters']['properties']['groups']['items']['enum']
        self.assertLessEqual({'memory_admin', 'garden_forum', 'garden_play', 'nowhere',
                              'mcp_weather'}, set(enum))
        self.assertIn('editing or deleting one', expand['function']['description'])
        self.assertIn('tools from the weather service', expand['function']['description'])

    def test_opening_the_forum_does_not_bring_nowhere_along(self):
        result, state, _ = self.chat.expand_capability(json.dumps({'groups': ['garden_forum']}))
        self.assertEqual(state, '成功')
        self.assertIn('mcp__galatea_garden__get_thread', result)
        names = self.names()
        self.assertIn('mcp__galatea_garden__get_thread', names)
        self.assertNotIn('mcp__nowhere__walk', names)
        self.assertNotIn('mcp__galatea_garden__nostos_status', names)

    def test_old_habit_of_opening_social_opens_every_part(self):
        _, state, _ = self.chat.expand_capability(json.dumps({'groups': ['social']}))
        self.assertEqual(state, '成功')
        self.assertLessEqual({'mcp__galatea_garden__get_thread', 'mcp__galatea_garden__nostos_status',
                              'mcp__nowhere__walk'}, self.names())

    def test_a_new_service_can_be_opened_by_its_own_group(self):
        _, state, _ = self.chat.expand_capability(json.dumps({'groups': ['mcp_weather']}))
        self.assertEqual(state, '成功')
        self.assertIn('mcp__weather__today', self.names())

    def test_inventory_lists_every_tool_whether_open_or_closed(self):
        report = self.chat.tool_schemas(inventory=True)
        tools = {row['tool']: row['group'] for row in report['rows']}
        self.assertIsNone(tools['hold'])
        self.assertEqual(tools['trace'], 'memory_admin')
        self.assertEqual(tools['mcp__weather__today'], 'mcp_weather')
        self.assertNotIn('expand_capability', tools)
        self.assertGreater(report['always_on_bytes'], 0)

    def test_configurable_tool_inventory_and_editor_use_rendered_schema(self):
        from veil.prompts.instructions import _tool_rows

        self.cfg.tools['host_execution'] = True
        self.tools.tools.append(tool('run_command'))
        self.chat.tool_aliases = {'run_command': 'build_here'}
        self.chat.active_tool_aliases = {'read_text_file': 'existing_turn'}
        description = 'A saved host-tool description.'
        with patch('veil.prompts.tool_overrides', return_value={'build_here': description}):
            schemas = self.chat.tool_schemas(full=True)
            inventory_rows = self.chat.tool_schemas(inventory=True)['rows']
            editor_rows = _tool_rows(self.chat)
        definition = next(x for x in schemas if x['function']['name'] == 'build_here')
        self.assertEqual(definition['function']['description'], description)
        row = next(x for x in inventory_rows if x['tool'] == 'run_command')
        self.assertEqual(row['name'], 'build_here')
        self.assertEqual(row['bytes'], len(json.dumps(definition, ensure_ascii=False).encode('utf-8')))
        editor = next(x for x in editor_rows if x['id'] == 'tool.build_here')
        self.assertEqual(editor['text'], description)
        self.assertEqual(self.chat.active_tool_aliases, {'read_text_file': 'existing_turn'})

    def test_memory_writes_do_not_advertise_a_1500_character_slice(self):
        # The slice notice is about long file/letter output. hold and trace write one memory, and
        # their own limits already decide what fits.
        schemas = {item['function']['name']: item['function']
                   for item in self.chat.tool_schemas(full=True)}
        for name in ('hold', 'trace'):
            self.assertNotIn('1500 new characters', schemas[name]['description'], name)


if __name__ == '__main__':
    unittest.main()
