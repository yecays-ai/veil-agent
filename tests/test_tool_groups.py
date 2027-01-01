import json
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.chat_fixture import (
    _model_script,
    _text_message,
    _tool_message,
    write_character,
)
from tests.file_tool_fixture import file_tool_options
from veil.chat import tool_dispatch as chat_dispatch
from veil.chat import tool_schemas as chat_tools
from veil.core.agent_types import UserError
from veil.core.veil_agent import Budget, Chat, Store, load_character
from veil.tools.tool_groups import group_of


def tool(name):
    return SimpleNamespace(name=name, description=f'{name} tool.', inputSchema={'type': 'object', 'properties': {}})


class ToolGroupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cfg = write_character(root, config='''[tools]
enabled = true
max_steps = 4
tool_groups = ["web", "github"]
''')
        store = Store(root / 'data')
        self.tools = SimpleNamespace(begin_request=lambda autonomy=False: None,
            tools=[tool('read_notes'), tool('rabbit_hole')],
            capability_event=None, capability_event_model=None, description='Tools. ',
            preview_summary=Mock(return_value='x'), invoke=Mock(return_value=('ok', '成功', 'x')))
        self.chat = Chat(self.cfg, store, Budget(store), Mock(), tools=self.tools, output=lambda *_: None)
        self.addCleanup(self.chat.mcp_services.close)
        schemas = patch.object(self.chat.mcp_services, 'schemas', return_value=[{
            'type': 'function',
            'function': {'name': 'mcp__github__get_me', 'description': 'Read fixture GitHub',
                         'parameters': {'type': 'object', 'properties': {}}},
        }])
        schemas.start()
        self.addCleanup(schemas.stop)
        # A schema alone has no official server annotation. Model the bound read-only tool.
        provider = patch.object(self.chat.mcp_services, 'managed_provider',
                                side_effect=lambda name: 'github' if name == 'mcp__github__get_me' else None)
        readable = patch.object(self.chat.mcp_services, 'subagent_readable',
                                side_effect=lambda name: name == 'mcp__github__get_me')
        provider.start()
        readable.start()
        self.addCleanup(provider.stop)
        self.addCleanup(readable.stop)

    def names(self):
        return {schema['function']['name'] for schema in chat_tools.tool_schemas(self.chat)}

    def test_partially_disconnected_groups_report_what_disappeared(self):
        from veil.tools.tool_groups import open_groups
        result, _ = open_groups({'groups': ['web', 'github']}, {'web': {'rabbit_hole': {}}}, set(), set())
        self.assertIn('rabbit_hole', result)
        self.assertIn('Unavailable: github', result)

    def test_inventory_tracks_connected_tools_without_starting_workers(self):
        from collections import Counter

        from veil.server.activity_view import _tool_inventory

        def names():
            return {row['name'] for row in _tool_inventory(self.chat, Counter())['rows']}

        schemas = self.chat.mcp_services.schemas
        connected = schemas.return_value
        self.assertIn('mcp__github__get_me', names())
        self.assertFalse(schemas.call_args.kwargs['start'])
        before = names()
        self.chat.turn.autonomy = self.chat.turn.force_reply = True
        self.assertEqual(names(), before)
        self.assertNotIn('stay_silent', self.names())
        schemas.return_value = []
        self.assertNotIn('mcp__github__get_me', names())
        schemas.return_value = connected
        self.assertIn('mcp__github__get_me', names())

    def test_external_mcp_groups_match_their_product_surfaces(self):
        for name, group in {
            'mcp__galatea_garden__get_thread': 'garden_forum',
            'mcp__galatea_garden__nostos_status': 'garden_play',
            'mcp__galatea_garden__join_game': 'garden_games',
            'mcp__galatea_garden__get_chat_messages': 'garden_games',
            'mcp__galatea_garden__review_drift_bottles': 'garden_more',
            'mcp__galatea_bottle__send_drift_bottle': 'garden_more',
            'mcp__nowhere__walk': 'nowhere',
        }.items():
            self.assertEqual(group_of(name), group, name)

    def test_printer_offers_live_preview_and_submit_without_expansion(self):
        import asyncio

        from scripts.veil_printer_mcp import server

        self.chat.tool_groups = ('other',)
        printer = [{'type': 'function', 'function': {'name': 'mcp__printer__' + entry.name,
                    'description': entry.description, 'parameters': entry.inputSchema}}
                   for entry in asyncio.run(server.list_tools())]
        with patch.object(self.chat.mcp_services, 'schemas', return_value=printer):
            names = self.names()
        self.assertLessEqual({'mcp__printer__preview_note', 'mcp__printer__preview_image',
                              'mcp__printer__submit_print'}, names)
        self.assertTrue({'mcp__printer__print_note', 'mcp__printer__read_print'}.isdisjoint(names))

    def test_subagent_is_available_on_demand_without_old_delegate(self):
        from veil.tools.tools_agent import FilesystemTools
        root = Path(self.tmp.name)
        store = Store(root / 'data')
        self.cfg.tools['tool_groups'] = ('lab',)
        self.cfg.tools['host_execution'] = True
        chat = Chat(self.cfg, store, Budget(store), Mock(), **file_tool_options(FilesystemTools(root, self.cfg, store)))
        chat.host_turn.owner_host_turn = True
        names = lambda: {item['function']['name'] for item in chat_tools.tool_schemas(chat)}
        self.assertNotIn('minime', names())
        directory = next(t['function'] for t in chat_tools.tool_schemas(chat) if t['function']['name'] == 'expand_capability')
        self.assertIn('minime: delegate to a subagent', directory['description'])
        self.assertIn('minime', chat_tools.expand_capability(chat, '{"groups":["lab"]}')[0])
        self.assertIn('minime', names())
        self.assertNotIn('delegate', names())
        chat.tool_groups = ('web', 'github')
        # Discovery no longer depends on the Lab group existing in role config.
        self.assertIn('minime', names())
        chat.tool_groups = ('lab',)
        chat.cfg.tools['enabled'] = False
        self.assertNotIn('minime', names())
        _, state, _ = chat_dispatch._invoke_subagent_tool(chat, {'task': 'Inspect'}, autonomy=False)
        self.assertEqual(state, '被拒绝')

    def test_model_expands_groups_through_dispatch_without_unlocking_other_tools(self):
        def group_schema():
            return next(s['function'] for s in chat_tools.tool_schemas(self.chat) if s['function']['name'] == 'expand_capability')

        def groups():
            return group_schema()['parameters']['properties']['groups']['items']['enum']

        self.assertIn('read_notes', self.names())
        self.assertNotIn('rabbit_hole', self.names())
        self.assertNotIn('mcp__github__get_me', self.names())
        self.assertEqual(groups(), ['web', 'github'])
        self.assertIn('rabbit_hole: web search', group_schema()['description'])
        self.assertNotIn('reason', group_schema()['parameters']['properties'])

        def dispatch(name, arguments, step):
            call = SimpleNamespace(id=f'c{step}', function=SimpleNamespace(
                name=name, arguments=json.dumps(arguments)))
            return chat_dispatch._execute_tool_call(self.chat, call, 'req', f'step:{step}', False, chat_tools.tool_schemas(self.chat))

        self.assertEqual(dispatch('expand_capability', {'groups': ['web'], 'tools': ['rabbit_hole']}, 0).state, '成功')
        self.assertIn('rabbit_hole', self.names())
        self.assertNotIn('mcp__github__get_me', self.names())
        self.assertEqual(dispatch('mcp__github__get_me', {}, 1).state, '被拒绝')
        self.tools.invoke.assert_not_called()
        self.assertEqual(groups(), ['github'])
        self.assertEqual(dispatch('expand_capability', {'groups': ['github']}, 2).state, '成功')
        self.assertNotIn('mcp__github__get_me', self.names())
        self.assertEqual(dispatch('expand_capability', {'groups': ['github'], 'tools': ['get_me']}, 3).state, '成功')
        self.assertIn('mcp__github__get_me', self.names())
        self.assertIn('github', groups())
        self.assertEqual(dispatch('expand_capability', {'groups': ['github'], 'tools': []}, 4).state, '成功')
        self.assertNotIn('mcp__github__get_me', self.names())
        self.assertNotIn('github_read', self.names())

    def test_bad_expand_requests_are_rejected(self):
        for arguments in ('{}', '{"groups": []}', '{"groups": ["lab"]}', '{"groups": [1]}',
                          '{"groups": ["web"], "extra": 1}', '[]'):
            result, state, _ = chat_tools.expand_capability(self.chat, arguments)
            self.assertEqual(state, '被拒绝', arguments)
        self.assertNotIn('rabbit_hole', self.names())

    def test_large_single_mcp_tool_can_be_selected_and_released(self):
        from veil.tools.subagents import _build_subagent_tools
        from veil.tools.tool_groups import grouped_schemas, offer_groups, open_groups

        name = 'mcp__sample__large'
        schemas = [{'type': 'function', 'function': {'name': name, 'description': '字' * 5000, 'parameters': {}}}]
        mcp = Mock()
        mcp.schemas.return_value = schemas
        mcp.permission_for.return_value = 'allow'
        mcp.managed_provider.return_value = None
        groups, dirs = grouped_schemas(schemas, ['other'], mcp)
        selected = set()
        children = _build_subagent_tools(None, mcp, host_access=False, mode='full', has_host_jobs=False,
                                         mcp_visibility=(['other'], selected))
        self.assertEqual([s['function']['name'] for s in children], ['expand_capability'])
        for choices in ([name], []):
            self.assertEqual(open_groups(dict(groups=list(groups), tools=choices), groups, dirs, selected)[1], '成功')
            offered = offer_groups(schemas, groups, dirs, selected)
            self.assertEqual([s['function']['name'] for s in offered], [*choices, 'expand_capability'])

    def test_selected_directory_tools_share_the_request_budget(self):
        read = 'mcp__github__get_me'
        write = 'mcp__github__create_pull_request'
        with patch.object(self.chat.mcp_services, 'managed_provider', return_value='github'), patch.object(
            self.chat.mcp_services, 'schemas', return_value=[
                {'type': 'function', 'function': {'name': read, 'description': 'read', 'parameters': {}}},
                {'type': 'function', 'function': {'name': write, 'description': 'write', 'parameters': {}}},
            ],
        ) as schemas:
            self.assertEqual(chat_tools.expand_capability(self.chat, {'groups': ['github'], 'tools': [read]})[1], '成功')
            with patch.dict('veil.tools.tool_groups.BUDGET', group=100):
                self.assertEqual(chat_tools.expand_capability(self.chat, {'groups': ['github_write'], 'query': 'write'})[1], '被拒绝')
                self.assertNotIn(write, self.names())
            self.assertEqual(chat_tools.expand_capability(self.chat, {'groups': ['github_write'], 'tools': [write]})[1], '成功')
            self.assertLessEqual({read, write}, self.names())
            with patch.dict('veil.tools.tool_groups.BUDGET', group=100):
                self.assertEqual(chat_tools.expand_capability(self.chat, {'groups': ['github_write'], 'tools': [write]})[1], '被拒绝')
                self.assertLessEqual({read, write}, self.names())
            self.assertIn('Released', chat_tools.expand_capability(self.chat, {'groups': ['github'], 'tools': []})[0])
            self.assertNotIn(read, self.names())
            self.assertIn(write, self.names())
            schemas.return_value = []
            self.assertNotIn(write, self.names())
            self.assertEqual(chat_tools.expand_capability(self.chat, {'groups': ['github_write']})[1], '被拒绝')

    def test_role_without_groups_offers_web_without_expansion(self):
        store = Store(Path(self.tmp.name) / 'data2')
        cfg = replace(self.cfg, tools={**self.cfg.tools, 'tool_groups': ()})
        chat = Chat(cfg, store, Budget(store), Mock(), tools=self.tools, output=lambda *_: None)
        names = {schema['function']['name'] for schema in chat_tools.tool_schemas(chat)}
        self.assertIn('rabbit_hole', names)
        self.assertIn('request_approval', names)
        self.assertFalse(names & {'expand_capability', 'swap_brain'})

    def test_unknown_group_in_config_is_refused(self):
        root = Path(self.tmp.name)
        path = root / 'characters' / 'test' / 'character.toml'
        path.write_text(path.read_text(encoding='utf-8').replace('["web", "github"]', '["not_a_real_group"]'), encoding='utf-8')
        with self.assertRaises(UserError):
            load_character(root, 'test')

    def test_last_tool_step_keeps_direct_tools_without_offering_expansion(self):
        self.cfg.tools['max_steps'] = 2
        self.cfg.provider['max_input_tokens'] = 32768
        self.chat.model.return_value = (_text_message('Done'), 50, 5, 0, 'stop')
        self.chat.send('Check my notes.')
        offered = {s['function']['name'] for s in self.chat.model.call_args.kwargs['tools']}
        self.assertEqual(offered, {s['function']['name'] for s in chat_tools.current_request_tool_schemas(self.chat)})
        self.assertIn('read_notes', offered)
        self.assertNotIn('expand_capability', offered)

    def test_last_selection_exposes_names_then_runs_only_the_chosen_tool(self):
        self.cfg.tools['max_steps'] = 3
        self.cfg.provider['max_input_tokens'] = 32768
        services = self.chat.mcp_services
        tool_name = 'mcp__github__list_issues'
        original = services.schemas.return_value[0]
        services.schemas.return_value.append({**original, 'function': dict(original['function'], name=tool_name)})
        services.managed_provider.side_effect = lambda name: 'github'
        services.subagent_readable.side_effect = lambda name: True

        def respond(messages, *, tools=None, **kwargs):
            offered = {item['function']['name']: item['function'] for item in tools or ()}
            if 'expand_capability' in offered:
                directory = offered['expand_capability']
                self.assertIn('Last selection', directory['parameters']['properties']['tools']['description'])
                choice = re.search(r'\bmcp__\w+__list_issues\b', directory['description']).group()
                reply = _tool_message(('select', 'expand_capability', {'groups': ['github'], 'tools': [choice]}))
            elif offered:
                self.assertNotIn('mcp__github__get_me', offered)
                reply = _tool_message(('read', offered[tool_name]['name'], {}))
            else:
                self.assertIn('Fixture issue', str(messages))
                reply = _text_message('Done')
            return reply, 50, 5, 0

        self.chat.model = respond
        with patch.object(services, 'invoke', return_value=('Fixture issue', '成功', tool_name)) as invoke:
            self.assertEqual(self.chat.send('List the issues.'), 'Done')
        invoke.assert_called_once()

    def test_last_selection_can_find_a_tool_beyond_the_first_page_by_purpose(self):
        self.cfg.tools['max_steps'] = 3
        self.cfg.provider['max_input_tokens'] = 32768
        services = self.chat.mcp_services
        services.managed_provider.side_effect = lambda name: 'github'
        services.subagent_readable.side_effect = lambda name: True
        base = services.schemas.return_value[0]
        catalog = [{**base, 'function': dict(base['function'], name=f'mcp__github__item_{i:04d}')} for i in range(1000)]
        catalog[-1]['function']['description'] = 'Find outstanding invoices.'
        services.schemas.return_value = catalog

        def respond(messages, *, tools=None, **kwargs):
            offered = {s['function']['name']: s['function'] for s in tools or ()}
            if 'expand_capability' in offered:
                menu = offered['expand_capability']
                self.assertNotIn('item_0999', str(menu))
                self.assertIn('query', menu['parameters']['properties'])
                group = next(g for g in menu['parameters']['properties']['groups']['items']['enum'] if g == 'github')
                reply = _tool_message(('find', menu['name'], {'groups': [group], 'query': 'outstanding invoices'}))
            elif offered:
                name, = [name for name in offered if name.startswith('mcp__')]
                self.assertIn('invoices', offered[name]['description'])
                reply = _tool_message(('read', name, {}))
            else:
                self.assertIn('Invoice 42', str(messages))
                reply = _text_message('Done')
            return reply, 50, 5, 0

        self.chat.model = respond
        with patch.object(services, 'invoke', return_value=('Invoice 42', '成功', 'fixture')) as invoke:
            self.assertEqual(self.chat.send('Find outstanding invoices on GitHub.'), 'Done')
        invoke.assert_called_once()
        self.assertEqual(invoke.call_args.args[0], catalog[-1]['function']['name'])

    def test_directory_pages_are_bounded_and_do_not_select_ambiguous_matches(self):
        from veil.tools.tool_groups import open_groups

        names = [f'mcp__fixture__item_{i:04d}' for i in range(1000)]
        groups = {'github': {name: {'function': {'name': name}} for name in reversed(names)}}
        selected, found = set(), []
        args = dict(groups=['github'], query='item')
        while True:
            page, status = open_groups(args, groups, {'github'}, selected)
            self.assertEqual(status, '成功')
            self.assertLess(len(page.encode()), 1600)
            found.extend(page.split(': ', 1)[1].split(', '))
            cursor = re.search(r'next_after=([^)]+)', page)
            if not cursor:
                break
            self.assertEqual(cursor[1], found[-1])
            self.assertLess(len(found), len(names))
            args['after'] = cursor[1]
        self.assertEqual(found, names)
        self.assertEqual(open_groups(dict(groups=['github'], query=' ', after=''), groups, {'github'}, selected),
                         open_groups(dict(groups=['github']), groups, {'github'}, selected))
        ordinary = {'web': {'rabbit_hole': {}}}
        self.assertEqual(open_groups(dict(groups=['web'], query='', after=' '), ordinary, set(), set()),
                         open_groups(dict(groups=['web']), ordinary, set(), set()))
        for bad in (dict(query='missing'), dict(after='gone'), dict(tools=['missing']),
                    dict(query='item_0001', tools=[]), dict(reason='retired')):
            result, status = open_groups(dict(groups=['github'], **bad), groups, {'github'}, selected)
            self.assertEqual(status, '被拒绝')
            self.assertLess(len(result.encode()), 1600)
        self.assertFalse(selected)

    def test_wake_reserves_only_the_tools_it_can_use(self):
        self.cfg.provider['max_input_tokens'] = 32768
        router = self.chat.model_router
        for limit, retry in ((1, None), (2, 'old')):
            self.chat.cfg = replace(self.cfg, autonomy={**(self.cfg.autonomy or {}), 'max_tool_steps': limit})
            self.chat.model, sent = _model_script(_text_message('Done'))
            if retry:
                self.chat.store.append('test/tools.jsonl', dict(request_id=retry, call_id='read', tool='my_log',
                                                              state='成功', autonomy_run_id='wake'))
            with self.chat.background_turn('wake'), patch.object(router, 'reserve_for_turn', wraps=router.reserve_for_turn) as reserve:
                self.chat.send('Check my notes.', autonomy=True, retry_of_request_id=retry)
            self.assertEqual(reserve.call_args.args[3], sent[0][1])
            names = {s['function']['name'] for s in sent[0][1]}
            self.assertIn('read_notes', names)
            self.assertNotIn('expand_capability', names)

    def test_autonomous_batch_using_last_slots_cannot_claim_to_open_a_group(self):
        self.cfg.provider['max_input_tokens'] = 32768
        self.chat.model, sent = _model_script(
            _tool_message(('a', 'expand_capability', {'groups': ['github'], 'tools': ['get_me']}),
                          ('b', 'dig_back', {'tool': 'never_used'})),
            _text_message('Done'))
        self.chat.cfg = replace(self.cfg, autonomy={**(self.cfg.autonomy or {}), 'max_tool_steps': 2})
        self.chat.send('Check the last activity.', autonomy=True)
        self.assertIn('expand_capability', {s['function']['name'] for s in sent[0][1]})
        self.assertIsNone(sent[1][1])
        reply = next(m for m in sent[1][0] if m.get('tool_call_id') == 'a')
        self.assertIn('No tool step remains', reply['content'])

    def test_tool_selection_belongs_to_one_turn_only(self):
        self.chat.cfg.provider['max_input_tokens'] = 32768
        browser = 'mcp__chrome_bridge__browser_snapshot'
        self.tools.tools.append(tool(browser))
        chat_tools.expand_capability(self.chat, '{"groups":["web"]}')
        self.chat.model.return_value = (_text_message('Done'), 50, 5, 0, 'stop')
        self.chat.send('Wake fixture', autonomy=True)
        self.chat.send('Second wake fixture', autonomy=True)
        with patch.object(self.chat.model_router, 'reserve_for_turn', side_effect=RuntimeError('no budget')):
            with self.assertRaisesRegex(RuntimeError, 'no budget'):
                self.chat.send('Rejected')
        self.chat.send('Continue')
        schemas = [{s['function']['name'] for s in call.kwargs['tools']} for call in self.chat.model.call_args_list]
        self.assertEqual([browser in group for group in schemas[:2]], [False, False])
        self.assertNotIn('rabbit_hole', schemas[-1])
        self.assertIn('expand_capability', schemas[-1])


if __name__ == '__main__':
    unittest.main()
