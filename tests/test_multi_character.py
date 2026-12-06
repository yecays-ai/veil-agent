"""Offline role acceptance, with old bytes kept as upgrade inputs."""
import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from veil.brain.learned_context import LearnedContext
from veil.brain.learned_evidence import SOURCE_RANK
from veil.core.character_config import identity_text, load_character, semantic_role
from veil.core.veil_agent import ActivityState, Budget, Chat, Store
from veil.life.life_records import LifeRecords
from veil.life.virtual_cards import can_apply


class MultiCharacterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        role = self.root / 'characters' / 'ghost'
        role.mkdir(parents=True)
        shutil.copyfile(Path(__file__).parent / 'fixtures/characters/ghost/character.toml', role / 'character.toml')
        (self.root / 'persona').mkdir()
        (self.root / 'persona/ghost.md').write_text('You are Ghost, a fictional test companion.', encoding='utf-8')
        self.cfg = load_character(self.root, 'ghost')
        self.store = Store(self.root / 'data')

    def test_ghost_first_request_and_renamed_config(self):
        for cfg in (self.cfg, replace(self.cfg, name='Echo', user_name='Mira', persona='You are Echo.')):
            model = Mock(return_value=('Fictional reply.', 100, 10, 0))
            chat = Chat(cfg, self.store, Budget(self.store), model, output=lambda _: None)
            chat.send('An offline greeting.')
            request = model.call_args.args[0]
            system = '\n'.join(str(row['content']) for row in request if row['role'] == 'system')
            self.assertIn(cfg.name, system)
            self.assertIn(cfg.user_name, system)
            self.assertNotIn('Peter', system)
            self.assertNotIn('{user_name}', system)
            self.assertEqual(identity_text('{character_name} asks {user_name}', cfg), f'{cfg.name} asks {cfg.user_name}')
        path = self.root / 'characters/ghost/character.toml'
        path.write_text(path.read_text(encoding='utf-8').replace('user_name = "Lan"\n', ''), encoding='utf-8')
        self.assertEqual(load_character(self.root, 'ghost').user_name, '用户')

    def test_legacy_life_moods_permissions_and_new_writes(self):
        records = LifeRecords(self.store, 'ghost', replace(self.cfg, user_name='Mira'))
        records.path.parent.mkdir(parents=True, exist_ok=True)
        old = {'id': 'old', 'kind': 'note', 'title': 'Lan said Peter should rest', 'content': '',
               'owner': 'Lan', 'created_by': 'Lan', 'updated_by': 'Peter',
               'created_at': '2026-01-01T10:00:00+08:00', 'updated_at': '2026-01-01T10:00:00+08:00',
               'date': '2026-01-01', 'state': 'active', 'history': []}
        records.path.write_text(json.dumps({'records': [old]}), encoding='utf-8')
        moods = {'days': {'2026-01-01': {'Lan': {'emoji': '🙂'}, 'Peter': {'emoji': '👻'}}}}
        records.moods_path.write_text(json.dumps(moods), encoding='utf-8')
        original = records.path.read_bytes(), records.moods_path.read_bytes()
        self.assertEqual(records.read()[0]['created_by'], 'user')
        self.assertEqual(records.read()[0]['updated_by'], 'character')
        self.assertEqual(records.read()[0]['title'], old['title'])
        self.assertEqual(set(records.moods()['2026-01-01']), {'user', 'character'})
        self.assertEqual(original, (records.path.read_bytes(), records.moods_path.read_bytes()))
        with self.assertRaisesRegex(ValueError, 'Mira wrote this record'):
            records.delete('old', 'character')
        self.assertEqual(original[0], records.path.read_bytes())
        new = records.write({'kind': 'event', 'title': 'Ghost appointment', 'date': '2026-01-02'}, 'character')
        self.assertEqual(new['created_by'], 'character')
        self.assertEqual(json.loads(records.path.read_text(encoding='utf-8'))['records'][0], old)
        records.set_mood('2026-01-02', 'character', '👻')
        saved = json.loads(records.moods_path.read_text(encoding='utf-8'))['days']
        self.assertEqual(saved['2026-01-01'], moods['days']['2026-01-01'])
        self.assertIn('character', saved['2026-01-02'])
        records.set_mood('2026-01-02', 'character', '')
        self.assertEqual(records.moods(), {'2026-01-01': {
            'user': {'emoji': '🙂'}, 'character': {'emoji': '👻'}}})
        self.assertEqual(json.loads(records.moods_path.read_text(encoding='utf-8')), moods)

    def test_tools_use_each_roles_configured_name(self):
        from veil.chat.tool_schemas import REQUEST_APPROVAL, render_tool_identity
        from veil.tools.executor_opencode import TOOL_SCHEMA
        for user in ('Mira', 'Lan'):
            cfg = replace(self.cfg, user_name=user)
            chat = Chat(cfg, self.store, Budget(self.store), Mock(), output=lambda _: None)
            chat.tool_groups = True
            approval = next(s['function'] for s in chat.tool_schemas(full=True)
                            if s['function']['name'] == 'request_approval')
            self.assertIn(f'decision card to {user}', approval['description'])
            workbench = render_tool_identity(TOOL_SCHEMA, cfg)['function']
            self.assertIn(f'asked of {user}', workbench['description'])
            self.assertIn(f'{user} is asked', workbench['parameters']['properties']['budget_cny']['description'])
        self.assertIn('{user_name}', REQUEST_APPROVAL['function']['description'])
        self.assertIn('{user_name}', TOOL_SCHEMA['function']['description'])

    def test_ghost_status_and_named_default_prompts(self):
        from veil import prompts
        from veil.server.web_agent import Hub
        cfg = replace(self.cfg, name='Echo', user_name='Mira')
        chat = Chat(cfg, self.store, Budget(self.store), Mock(), output=lambda _: None)
        hub = Hub(cfg.name, ActivityState(self.store.root / 'ghost/resident-state.json'),
                  data_root=self.store.root, config_root=self.root)
        hub.chat = chat
        state = hub.snapshot(0)
        self.assertEqual((state['character_name'], state['user_name']), ('Echo', 'Mira'))
        for path in prompts.DEFAULTS.glob('*.md'):
            text = identity_text(path.read_text(encoding='utf-8'), cfg)
            self.assertNotIn('{user_name}', text, path.name)
            self.assertNotIn('{character_name}', text, path.name)
        for old, expected in [('Lan', 'user'), ('lan', 'user'), ('Peter', 'character'),
                              ('peter', 'character'), ('assistant', 'character'), ('evidence', 'evidence')]:
            self.assertEqual(semantic_role(old), expected)

    def test_legacy_cards_remain_readable_without_changing_history(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(), output=lambda _: None)
        card = {'type': 'gift', 'icon': '🎁', 'content': 'Old gift', 'sender': 'Lan',
                'recipient': 'assistant', 'status': 'pending'}
        self.store.append(chat.path, {'message_id': 'old-card', 'role': 'user',
                                     'content': 'Lan sent Peter an old gift.', 'virtual_card': card})
        path = self.store.root / chat.path
        old_bytes = path.read_bytes()
        self.assertTrue(can_apply(card, 'character', 'accept'))
        self.assertFalse(can_apply(card, 'user', 'accept'))
        chat.history, chat.rounds = chat.recent()
        self.assertIn('old-card', chat.virtual_card_context())
        self.assertEqual(path.read_bytes(), old_bytes)
        row, _ = chat.create_virtual_card('character', 'gift', {'content': 'New gift'})
        self.assertEqual(row['virtual_card']['sender'], 'character')
        self.assertEqual(row['role'], 'assistant')  # chat protocol role stays unchanged
        self.assertTrue(path.read_bytes().startswith(old_bytes))

    def test_old_sources_keep_priority_and_unrelated_save_preserves_old_values(self):
        profile = LearnedContext(self.store.root, 'ghost', {'file': 'learned-context.json'}, cfg=self.cfg)
        data = profile.read()
        old_items = [{'id': 'old-user', 'text': 'An explicit user boundary.', 'status': 'confirmed',
                      'source': 'lan', 'locked': True, 'sources': []},
                     {'id': 'old-character', 'text': 'A tentative interpretation.', 'status': 'uncertain',
                      'source': 'peter', 'sources': []}]
        data['relationship']['items'] = old_items
        profile.path.write_text(json.dumps(data), encoding='utf-8')
        old_bytes = profile.path.read_bytes()
        loaded = profile.read()
        self.assertEqual([item['source'] for item in loaded['relationship']['items']], ['user', 'character'])
        self.assertEqual(profile.path.read_bytes(), old_bytes)
        self.assertGreater(SOURCE_RANK[semantic_role('lan')], SOURCE_RANK['evidence'])
        self.assertGreater(SOURCE_RANK['evidence'], SOURCE_RANK[semantic_role('peter')])
        self.assertIsNotNone(profile._automatic_write_error(loaded, 'Replacement', previous=loaded['relationship']['items'][0]))
        profile.save_section('growth', 'A fictional lesson from an offline test.')
        self.assertEqual(json.loads(profile.path.read_text(encoding='utf-8'))['relationship']['items'], old_items)
