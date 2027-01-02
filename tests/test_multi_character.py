"""Offline role acceptance, with old bytes kept as upgrade inputs."""
import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from tests.calendar_fixture import stored_records
from veil.brain.learned_context import LearnedContext
from veil.brain.learned_evidence import SOURCE_RANK
from veil.core.agent_types import identity_text, semantic_role
from veil.core.character_config import load_character
from veil.core.veil_agent import ActivityState, Budget, Chat, Store
from veil.life import virtual_cards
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
            Path(cfg.persona_path).write_text(cfg.persona, encoding='utf-8')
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

    def test_migrated_life_moods_permissions_and_new_writes(self):
        from veil.life.calendar_db import save_record

        records = LifeRecords(self.store, 'ghost', replace(self.cfg, user_name='Mira'))
        old = {'id': 'old', 'kind': 'note', 'title': 'Lan said Peter should rest', 'content': '',
               'owner': 'user', 'created_by': 'user', 'updated_by': 'character', 'revision': 0,
               'created_at': '2026-01-01T10:00:00+08:00', 'updated_at': '2026-01-01T10:00:00+08:00',
               'date': '2026-01-01', 'state': 'active', 'history': []}
        with records.transaction() as db:
            save_record(db, old)
        records.set_mood('2026-01-01', 'user', '🙂')
        records.set_mood('2026-01-01', 'character', '👻')
        moods = records.moods()
        self.assertEqual(stored_records(records)[0]['created_by'], 'user')
        self.assertEqual(stored_records(records)[0]['updated_by'], 'character')
        self.assertEqual(stored_records(records)[0]['title'], old['title'])
        self.assertEqual(set(records.moods()['2026-01-01']), {'user', 'character'})
        from veil.tools.approvals import ApprovalDenied
        with self.assertRaises(ApprovalDenied):
            records.delete('old', 'character')
        new = records.write({'kind': 'event', 'title': 'Ghost appointment', 'date': '2026-01-02'}, 'character')
        self.assertEqual(new['created_by'], 'character')
        with records.transaction() as db:
            stored = json.loads(db.execute("SELECT body FROM records WHERE id='old'").fetchone()[0])
            self.assertNotIn('history', stored)
            self.assertEqual(dict(stored, history=[]), stored_records(records)[0])
            self.assertEqual(stored['title'], old['title'])
            self.assertEqual((stored['created_by'], stored['updated_by']), ('user', 'character'))
        records.set_mood('2026-01-02', 'character', '👻')
        self.assertIn('character', records.moods()['2026-01-02'])
        records.set_mood('2026-01-02', 'character', '')
        self.assertEqual(records.moods(), moods)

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
        self.assertIn('old-card', virtual_cards.virtual_card_context(chat))
        self.assertEqual(path.read_bytes(), old_bytes)
        row, _ = virtual_cards.create_virtual_card(chat, 'character', 'gift', {'content': 'New gift'})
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
        with profile._storage(writing=True) as db:
            db.execute('UPDATE revisions SET body=? WHERE seq=(SELECT MAX(seq) FROM revisions)', (json.dumps(data),))
        old_bytes = profile.path.read_bytes()
        loaded = profile.read()
        self.assertEqual([item['source'] for item in loaded['relationship']['items']], ['user', 'character'])
        self.assertEqual(profile.path.read_bytes(), old_bytes)
        self.assertGreater(SOURCE_RANK[semantic_role('lan')], SOURCE_RANK['evidence'])
        self.assertGreater(SOURCE_RANK['evidence'], SOURCE_RANK[semantic_role('peter')])
        self.assertIsNotNone(profile._automatic_write_error(loaded, 'Replacement', previous=loaded['relationship']['items'][0]))
        profile.save_section('growth', 'A fictional lesson from an offline test.')
        with profile._storage() as db:
            self.assertEqual(json.loads(profile._current(db))['relationship']['items'], old_items)

    def test_two_roles_use_own_chat_tools_and_http_views(self):
        from types import SimpleNamespace

        from starlette.applications import Starlette
        from starlette.testclient import TestClient

        from veil.brain.brain_health import health_target
        from veil.server.web_agent import Hub, LocalRequestHandler

        nova_dir = self.root / 'characters/nova'
        nova_dir.mkdir()
        fixture = (self.root / 'characters/ghost/character.toml').read_text(encoding='utf-8')
        (nova_dir / 'character.toml').write_text(fixture.replace('Ghost', 'Nova').replace('ghost', 'nova').replace('"Lan"', '"Robin"'), encoding='utf-8')
        (self.root / 'persona/nova.md').write_text('You are Nova, a fictional companion.', encoding='utf-8')
        (self.root / 'persona/ghost.md').write_text('You are Echo.', encoding='utf-8')
        cfgs = (replace(self.cfg, name='Echo', user_name='Mira'), load_character(self.root, 'nova'))
        hubs = []
        for cfg in cfgs:
            with self.subTest(role=cfg.id):
                provider = Mock(return_value=(f'Reply from {cfg.name}', 100, 10, 0))
                chat = Chat(cfg, self.store, Budget(self.store), provider, output=lambda _: None)
                chat.send(f'Greeting for {cfg.name}.')
                system = '\n'.join(str(row['content']) for row in provider.call_args.args[0] if row['role'] == 'system')
                self.assertIn(cfg.name, system)
                self.assertIn(cfg.user_name, system)
                self.assertNotIn('Peter', system)
                self.assertNotIn(next(c.name for c in cfgs if c.id != cfg.id), system)
                self.assertTrue(any(row.get('content') == f'Reply from {cfg.name}' for row in self.store.read(chat.path)))
                title = f'{cfg.name} own appointment'
                result, _, _ = chat.life_records.invoke({'action': 'create', 'kind': 'event', 'title': title, 'date': '2026-01-02'})
                self.assertEqual(json.loads(result)['title'], title)
                self.store.append(f'{cfg.id}/recall-diagnostics.jsonl', {
                    'request_id': f'{cfg.id}-recall', 'retrieval': {'backend': 'brain', 'count': 1, 'ids': [cfg.id]},
                    'lifecycle': {'received': [cfg.id], 'delivered': True},
                })
                hub = Hub(cfg.name, ActivityState(self.store.root / cfg.id / 'resident-state.json'), data_root=self.store.root, config_root=self.root)
                hub.chat = chat
                hubs.append(hub)
                self.assertEqual(health_target(hub)[2:], (cfg.id, self.store.root / cfg.id / 'brain.db'))
        for hub in [*hubs, hubs[0]]:
            cfg = hub.chat.cfg
            other = next(c for c in cfgs if c.id != cfg.id)
            server = SimpleNamespace(hub=hub, token='fixture-token', gateway_token=None, server_address=('127.0.0.1', 65100))
            app = Starlette(routes=LocalRequestHandler.routes(server))
            with TestClient(app, base_url='http://127.0.0.1:65100', headers={'X-Token': 'fixture-token'}) as client:
                self.assertEqual(hub.snapshot(0)['character_name'], cfg.name)
                self.assertEqual(hub.snapshot(0)['user_name'], cfg.user_name)
                self.assertEqual(client.get('/api/health').json()['role_id'], cfg.id)
                response = client.get('/api/life')
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn(f'{cfg.name} own appointment', response.text)
                self.assertNotIn(f'{other.name} own appointment', response.text)
                response = client.get('/api/brain/recall-turns')
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn(f'{cfg.id}-recall', response.text)
                self.assertNotIn(f'{other.id}-recall', response.text)
                self.assertIn('retrieval', response.text)

    def test_same_role_file_collision_and_retired_markdown_profile_rejected(self):
        from veil.core.agent_types import UserError

        base_toml = (self.root / 'characters/ghost/character.toml').read_text(encoding='utf-8')
        # P0: same role persona and user_persona pointing to the same file must be rejected.
        (self.root / 'characters/ghost/character.toml').write_text(
            base_toml + '\n[user_persona]\nfile = "ghost.md"\n', encoding='utf-8')
        with self.assertRaisesRegex(UserError, '路径冲突'):
            load_character(self.root, 'ghost')
        # P1: retired profile.learned = false must be rejected without touching existing .md file.
        legacy_md = self.root / 'data/ghost/legacy.md'
        legacy_md.parent.mkdir(parents=True, exist_ok=True)
        legacy_md.write_text('Keep untouched', encoding='utf-8')
        (self.root / 'characters/ghost/character.toml').write_text(
            base_toml + '\n[profile]\nfile = "legacy.md"\nlearned = false\n', encoding='utf-8')
        with self.assertRaisesRegex(UserError, 'learned = false'):
            load_character(self.root, 'ghost')
        self.assertEqual(legacy_md.read_text(encoding='utf-8'), 'Keep untouched')
        # Intentional cross-role sharing of persona file remains allowed.
        (self.root / 'characters/ghost/character.toml').write_text(base_toml, encoding='utf-8')
        (self.root / 'characters/twin').mkdir()
        (self.root / 'characters/twin/character.toml').write_text(
            base_toml.replace('"Ghost"', '"Twin"'), encoding='utf-8')
        self.assertEqual(load_character(self.root, 'twin').persona, load_character(self.root, 'ghost').persona)
