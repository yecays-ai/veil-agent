from tests.test_wake_control import write_wake_character
"""Ticket 357: every tool is registered in one table, rarely used ones are opened on demand, and the text carried
on every request has a ceiling. Fictional tools and a fake model only."""
from veil.chat import tool_schemas as chat_tools
import importlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.tools.tool_groups import (ALWAYS_ON, BUDGET, GROUP_TOOL_NAMES, OVERSIZE_EXEMPT,
                                    group_of, inventory)
from veil.tools.tool_aliases import alias_tool_schemas
from veil.core.veil_agent import Budget, Chat, Store, load_character

PETER_GROUPS = ('web', 'github', 'desktop_control', 'memory_admin', 'lab', 'self',
                'garden_forum', 'garden_play', 'garden_games', 'garden_more', 'nowhere', 'other')
# Modules whose tool definitions are plain values in the repository (MCP services define theirs at run time).
SCHEMA_MODULES = ('veil.core.veil_agent', 'veil.core.model_routing', 'veil.chat.tool_schemas', 'veil.brain.memory_native', 'veil.autonomy.long_tasks', 'veil.tools.tools_agent', 'veil.tools.host_execution', 'veil.tools.subagents', 'veil.life.life_records', 'veil.life.wallet',
                  'veil.tools.host_files', 'veil.windows.windows_interaction', 'veil.windows.windows_observer', 'veil.autonomy.thoughts',
                  'veil.chat.chat_search', 'veil.chat.interactions', 'veil.integrations.mcp_services', 'veil.life.virtual_cards',
                  'veil.integrations.web_tools', 'veil.windows.screen_pop', 'veil.life.lab_games', 'veil.life.lab_preview', )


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
        from veil.tools.tool_access import LOCAL_TOOL_POLICIES
        known = LOCAL_TOOL_POLICIES.keys() | repository_schemas().keys()
        unregistered = sorted(name for name in known if group_of(name) == 'other')
        self.assertEqual(unregistered, [], 'add these tools to ALWAYS_ON or a group in tool_groups.py')

    def test_a_tool_sits_in_one_place_only(self):
        grouped = [name for names in GROUP_TOOL_NAMES.values() for name in names]
        self.assertEqual(len(grouped), len(set(grouped)))
        self.assertEqual(ALWAYS_ON & set(grouped), set())

    def test_access_metadata_separates_readonly_and_side_effects(self):
        from veil.autonomy import long_tasks
        from veil.tools.subagents import SUBAGENT_READONLY_NAMES
        from veil.tools.tool_access import READ_ONLY_TOOLS, tools_with
        self.assertIn('read_text_file', READ_ONLY_TOOLS)
        self.assertFalse(long_tasks.LongTaskStore.is_side_effect('read_text_file'))
        self.assertTrue(long_tasks.LongTaskStore.is_side_effect('write_file'))
        self.assertTrue(SUBAGENT_READONLY_NAMES.isdisjoint(tools_with('w')))
        self.assertEqual(tools_with('r') & tools_with('w'), frozenset())
        self.assertEqual(tools_with('d') & tools_with('w'), frozenset())
        self.assertNotIn('run_command', SUBAGENT_READONLY_NAMES)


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
        report = inventory(schemas, PETER_GROUPS, aliases, selected=['mcp__weather__today'])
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
        groups = ', '.join(f'"{name}"' for name in PETER_GROUPS)
        self.cfg = write_wake_character(root, config=f'''[tools]
enabled = true
max_steps = 4
tool_groups = [{groups}]
''')
        store = Store(root / 'data')
        self.tools = SimpleNamespace(begin_request=lambda autonomy=False: None,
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
        for legacy in ('"xiaohongshu"', '"xiaohongshu", "web"'):
            with self.subTest(legacy=legacy):
                migrated = old.replace('"web"', legacy)
                file.write_text(migrated, encoding='utf-8')
                self.assertEqual(load_character(root, 'test').tools['tool_groups'], PETER_GROUPS)

        file.write_text(old.replace('desktop_files', 'unknown_group'), encoding='utf-8')
        with self.assertRaises(UserError):
            load_character(root, 'test')

    def names(self):
        return {item['function']['name'] for item in chat_tools.tool_schemas(self.chat)}

    def test_first_autonomous_request_can_search_and_read_public_pages(self):
        from tests.test_subagents import _call, _text_msg, _tool_msg
        from veil.integrations.web_tools import WebTools
        from contextlib import ExitStack
        from veil.tools.tools_agent import FilesystemTools, open_tool_services

        root, store = Path(self.tmp.name), self.chat.store
        self.cfg.web = {'enabled': True}
        self.cfg.tool_aliases = {'web_search': 'rabbit_hole', 'web_fetch': 'skim_page'}
        self.cfg.provider['max_input_tokens'] = 16000
        result_url = 'https://example.org/fixture'
        worker = Mock()
        worker.call.return_value = 'Fictional public page excerpt.'
        with patch('veil.integrations.web_tools._fetch_python', return_value='fixture'), \
             patch('veil.integrations.web_tools.DDGS', new=Mock()):
            files = FilesystemTools(root, self.cfg, store)
            web = WebTools(root, self.cfg, worker_factory=lambda _: worker)
            stack = ExitStack()
            self.addCleanup(stack.close)
            tools, *_ = open_tool_services(stack, files, None, lambda *_: web, None)
        seen = []
        def model(messages, **kwargs):
            names = {item['function']['name'] for item in kwargs['tools']}
            seen.append(names)
            if len(seen) == 1:
                self.assertTrue({'rabbit_hole', 'skim_page', 'expand_capability'} <= names)
                self.assertTrue({'web_research', 'run_command'}.isdisjoint(names))
                reply = _tool_msg([_call('rabbit_hole', {'query': 'fictional example'}, 'search')])
            elif len(seen) == 2:
                self.assertTrue(any(result_url in str(row['content']) for row in messages if row['role'] == 'tool'))
                reply = _tool_msg([_call('skim_page', {'url': result_url}, 'read')])
            else:
                self.assertTrue(any('Fictional public page excerpt.' in str(row['content'])
                                    for row in messages if row['role'] == 'tool'))
                reply = _text_msg('Read it.')
            return reply, 10, 2, 0

        chat = Chat(self.cfg, store, Budget(store), model, tools=tools, files=files, output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        with patch.object(web, '_find_results',
                          return_value=([('Fictional result', result_url, 'sample')], None)):
            chat.send('Look up this fictional example.', autonomy=True)
        self.assertEqual(len(seen), 3)
        self.assertEqual(worker.call.call_args.args[1]['url'], result_url)
        chat.turn.autonomy = False
        self.assertTrue({'rabbit_hole', 'skim_page'}.isdisjoint(
            {item['function']['name'] for item in chat_tools.tool_schemas(chat)}))

    def test_work_entry_points_are_visible_on_the_first_model_request(self):
        self.chat.tool_groups = tuple(g for g in PETER_GROUPS if g != 'web')
        self.cfg.provider['max_input_tokens'] = 65536
        direct = {'run_command', 'list_directory', 'read_text_file', 'write_file',
                  'windows_observe', 'peek_screen', 'snooping_around', 'desktop_icons_read',
                  'desktop_icons_arrange', 'desktop_icons_restore', 'preview_lab_page', 'open_lab_game',
                  'lab_file_digest', 'ambush_your_screen'}
        extra = {'web_search', 'web_fetch', 'web_research', 'read_image', 'windows_control_action'}
        self.chat.tool_aliases = {'windows_foreground': 'peek_screen', 'windows_list': 'snooping_around',
                                  'screen_pop': 'ambush_your_screen'}
        aliases = {name: original for original, name in self.chat.tool_aliases.items()}
        self.tools.tools = [tool(aliases.get(n, n)) for n in sorted(direct | extra)]
        printer = {'mcp__printer__preview_note', 'mcp__printer__preview_image', 'mcp__printer__submit_print'}
        self.chat.mcp_services.schemas.return_value = [schema(n) for n in sorted(printer | {'mcp__printer__read_print'})]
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
            self.assertLessEqual(printer | {'send_message'}, set(names))
            self.assertNotIn('mcp__printer__read_print', names)
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['web', 'lab', 'desktop_control']}))
        self.assertLessEqual(extra, self.names())
        self.assertNotIn('append_file', self.names())

    def test_everyday_tools_stay_and_rare_ones_wait_behind_expand(self):
        names = self.names()
        self.assertLessEqual({'read_text_file', 'hold', 'send_message', 'expand_capability'}, names)
        for hidden in ('read_image', 'trace', 'mcp__galatea_garden__get_thread',
                       'mcp__nowhere__walk', 'mcp__weather__today'):
            self.assertNotIn(hidden, names)
        expand = next(item for item in chat_tools.tool_schemas(self.chat) if item['function']['name'] == 'expand_capability')
        enum = expand['function']['parameters']['properties']['groups']['items']['enum']
        self.assertLessEqual({'memory_admin', 'garden_forum', 'garden_play', 'nowhere',
                              'mcp_weather'}, set(enum))
        self.assertIn('editing or deleting one', expand['function']['description'])
        self.assertIn('tools from the weather service', expand['function']['description'])

    def test_opening_the_forum_does_not_bring_nowhere_along(self):
        result, state, _ = chat_tools.expand_capability(self.chat, json.dumps({'groups': ['garden_forum']}))
        self.assertEqual(state, '成功')
        self.assertIn('mcp__galatea_garden__get_thread', result)
        names = self.names()
        self.assertIn('mcp__galatea_garden__get_thread', names)
        self.assertNotIn('mcp__nowhere__walk', names)
        self.assertNotIn('mcp__galatea_garden__nostos_status', names)

    def test_old_habit_of_opening_social_opens_every_part(self):
        _, state, _ = chat_tools.expand_capability(self.chat, json.dumps({'groups': ['social']}))
        self.assertEqual(state, '成功')
        self.assertLessEqual({'mcp__galatea_garden__get_thread', 'mcp__galatea_garden__nostos_status',
                              'mcp__nowhere__walk'}, self.names())

    def test_managed_github_is_grouped_by_provider_not_service_alias(self):
        custom = 'mcp__github__get_me'
        official = 'mcp__peter_github__get_me'
        write = 'mcp__peter_github__create_issue'
        self.chat.mcp_services.schemas.return_value = [schema(custom), schema(official), schema(write)]
        self.chat.mcp_services.managed_provider.side_effect = lambda name: 'github' if name in (official, write) else None
        self.chat.mcp_services.subagent_readable.side_effect = lambda name: name == official
        self.assertTrue({custom, official, write}.isdisjoint(self.names()))
        def choose(group, **kwargs):
            return chat_tools.expand_capability(self.chat, json.dumps({'groups': [group], **kwargs}))[:2]
        self.chat.mcp_services.github_work = ('sample/real-project', 'veil/fixture/', 'trunk')
        directory, _ = choose('github')
        self.assertIn('get_me', directory)
        self.assertIn('Local checkout: sample/real-project', directory)
        self.assertNotIn('create_issue', choose('github')[0])
        self.assertNotIn('github', chat_tools.tool_schemas(self.chat, inventory=True)['group_bytes'])
        self.assertTrue({custom, official, write}.isdisjoint(self.names()))
        self.assertEqual(choose('github', tools=['get_me'])[1], '成功')
        self.assertIn(official, self.names())
        self.assertGreater(chat_tools.tool_schemas(self.chat, inventory=True)['group_bytes']['github'], 0)
        for wrong in ([custom], ['create_issue'], ['invented']):
            self.assertEqual(choose('github', tools=wrong)[1], '被拒绝')
        self.assertEqual(choose('github', tools=['get_me'] * 4)[1], '成功')
        self.assertTrue({custom, write}.isdisjoint(self.names()))
        self.assertEqual(choose('github_write', tools=['create_issue'])[1], '成功')
        self.assertIn(write, self.names())
        self.assertNotIn(official, self.names())
        chat_tools._tick_expanded_groups(self.chat, False)
        self.assertNotIn(write, self.names())
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['mcp_github']}))
        self.assertIn(custom, self.names())

    def test_managed_github_direct_reads_require_official_boolean_hint(self):
        from veil.integrations.mcp_policy import readable, tool_policy
        for tool, hint in [('get_me', True), ('get_me', False), ('get_a_new_feature', True), ('issue_write', None), ('issue_write', 'true')]:
            expected = hint is True
            self.assertEqual(readable('github', tool, hint), expected)
            self.assertEqual(tool_policy('github', tool, read_hint=hint)[0], 'allow' if expected else 'ask')

    def test_managed_chrome_bridge_uses_web_group_even_after_an_id_collision(self):
        official = [f'mcp__peter_chrome_bridge__tool_{i}' for i in range(21)]
        custom = 'mcp__chrome_bridge__tool_0'
        self.chat.mcp_services.schemas.return_value = [schema(name) for name in [custom, *official]]
        self.chat.mcp_services.managed_provider.side_effect = lambda name: 'chrome_bridge' if name in official else None
        self.assertTrue(set(official).isdisjoint(self.names()))
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['web']}))
        self.assertLessEqual(set(official), self.names())
        advanced = 'mcp__peter_chrome_bridge__browser_evaluate'
        wait = 'mcp__peter_chrome_bridge__browser_wait_for'
        self.chat.mcp_services.schemas.return_value.extend([schema(advanced), schema(wait)])
        self.chat.mcp_services.managed_provider.side_effect = lambda name: 'chrome_bridge' if name in [*official, advanced, wait] else None
        self.assertIn(wait, self.names())
        self.assertNotIn(advanced, self.names())
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['web_advanced']}))
        self.assertIn(advanced, self.names())
        self.assertNotIn(custom, self.names())
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['mcp_chrome_bridge']}))
        self.assertIn(custom, self.names())

    def test_a_new_service_can_be_opened_by_its_own_group(self):
        _, state, _ = chat_tools.expand_capability(self.chat, json.dumps({'groups': ['mcp_weather']}))
        self.assertEqual(state, '成功')
        self.assertIn('mcp__weather__today', self.names())

    def test_configurable_tool_inventory_and_editor_use_rendered_schema(self):
        from veil.prompts.instructions import _tool_rows

        self.cfg.tools['host_execution'] = True
        self.tools.tools.append(tool('run_command'))
        self.chat.tool_aliases = {'run_command': 'build_here'}
        self.chat.active_tool_aliases = {'read_text_file': 'existing_turn'}
        description = 'A saved host-tool description.'
        with patch('veil.prompts.tool_overrides', return_value={'build_here': description}):
            schemas = chat_tools.tool_schemas(self.chat, full=True)
            inventory_rows = chat_tools.tool_schemas(self.chat, inventory=True)['rows']
            editor_rows = _tool_rows(self.chat)
        definition = next(x for x in schemas if x['function']['name'] == 'build_here')
        self.assertEqual(definition['function']['description'], description)
        row = next(x for x in inventory_rows if x['tool'] == 'run_command')
        self.assertEqual(row['name'], 'build_here')
        self.assertEqual(row['bytes'], len(json.dumps(definition, ensure_ascii=False).encode('utf-8')))
        editor = next(x for x in editor_rows if x['id'] == 'tool.build_here')
        self.assertEqual(editor['text'], description)
        self.assertEqual(self.chat.active_tool_aliases, {'read_text_file': 'existing_turn'})


if __name__ == '__main__':
    unittest.main()
