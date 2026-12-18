import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from veil.core.model_settings import FOLLOW_CHAT, ModelSettings, SettingsError
from veil.core.veil_agent import Budget, Chat, Store, background_cfg, load_character, make_model
from veil.core.agent_types import UserError

TOML = '''name = "Test"
provider = "fake"
persona = "persona/test.md"
history_rounds = 20
max_output_tokens = 50
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[providers.other]
model = "other-model"
base_url = "https://other.invalid/v1"
api_key_env = "OTHER_KEY"
max_input_tokens = 6000
input_cny_per_million = "4"
cached_input_cny_per_million = "1"
output_cny_per_million = "16"
'''

RELAY = {'endpoints': [{'name': 'relay', 'base_url': 'https://relay.invalid/v1/', 'key': 'sk-fake-relay-1234'}],
         'models': [], 'limits': {'daily_cny': '30', 'monthly_cny': '600'}}


class ModelSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Fictional test persona', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text(TOML, encoding='utf-8')
        (self.root / '.env').write_text('FAKE_KEY=fake\n', encoding='utf-8')

    def add_relay(self, per_call=True):
        cfg = load_character(self.root, 'test')
        view = cfg.models.save(RELAY)
        endpoint = view['endpoints'][0]['id']
        model = {'endpoint': endpoint, 'model': '[k]fake-sonnet', 'label': 'Sonnet', 'thinking': True,
                 'max_input_tokens': 64000}
        model.update({'billing': 'call', 'cny_per_call': '0.06'} if per_call else
                     {'billing': 'tokens', 'input_cny_per_million': '20', 'output_cny_per_million': '100'})
        payload = {**RELAY, 'endpoints': [{k: v for k, v in view['endpoints'][0].items()
                                           if k in ('id', 'name', 'base_url')}], 'models': [model]}
        view = cfg.models.save(payload)
        return cfg, next(m['id'] for m in view['models'] if not m['builtin'])

    def test_phone_parameters_save_and_reset_keep_desktop_only_values(self):
        cfg, _ = self.add_relay()
        desktop = {'extra_body': {'seed': 17}, 'extra_headers': {'X-Name': 'local'}}
        cfg.models.save({'request_options': {
            'peter': {**desktop, 'temperature': 0.4},
            'glance': {'top_p': 0.7},
        }})
        values = {'temperature': 0, 'top_p': 0.75, 'max_tokens': 12, 'reasoning_effort': 'high'}
        patch = {'request_parameters': {'role': 'peter', 'values': values}}
        expected = {'peter': {**desktop, **values}, 'glance': {'top_p': 0.7}}
        self.assertEqual(cfg.models.save(patch)['request_options'], expected)
        self.assertEqual(load_character(self.root, 'test').models.public()['request_options'], expected)
        with self.assertRaises(SettingsError):
            cfg.models.save({'request_parameters': {'role': 'peter', 'values': {'extra_body': {}}}})
        self.assertEqual(cfg.models.save({'request_parameters': {'role': 'peter', 'values': {}}})['request_options'],
                         {'peter': desktop, 'glance': {'top_p': 0.7}})

    def test_key_goes_to_env_only_and_is_masked(self):
        cfg, _ = self.add_relay()
        saved = (self.root / 'data' / 'test' / 'models.json').read_text(encoding='utf-8')
        self.assertNotIn('sk-fake-relay-1234', saved)
        env = (self.root / '.env').read_text(encoding='utf-8')
        self.assertIn('sk-fake-relay-1234', env)
        self.assertIn('FAKE_KEY=fake', env)
        view = cfg.models.public()
        self.assertNotIn('sk-fake-relay-1234', json.dumps(view))
        self.assertEqual(view['endpoints'][0]['key_hint'], '…1234')
        self.assertEqual(view['endpoints'][0]['base_url'], 'https://relay.invalid/v1')

    def test_reasoning_field_is_explicit_and_defaults_to_legacy(self):
        cfg, model_id = self.add_relay()
        cfg.models.use('peter', model_id)
        _model_id, _name, provider = cfg.models.chosen('peter')
        self.assertNotIn('reasoning_field', provider)
        data = cfg.models.data
        data['models'][0]['reasoning_field'] = 'reasoning'
        cfg.models.save(data)
        _model_id, _name, provider = cfg.models.chosen('peter')
        self.assertEqual(provider['reasoning_field'], 'reasoning')
        data['models'][0]['reasoning_field'] = 'guessed_alias'
        with self.assertRaises(SettingsError):
            cfg.models.save(data)

    def test_custom_model_keeps_explicit_image_input_capability(self):
        cfg, model_id = self.add_relay()
        data = cfg.models.data
        data['models'][0]['input_modalities'] = ['text', 'image']
        cfg.models.save(data)
        cfg.models.use('peter', model_id)
        self.assertEqual(cfg.models.chosen('peter')[2]['input_modalities'], ['text', 'image'])

    def test_settings_edit_preserves_hidden_modalities_only_for_the_same_model(self):
        cfg, _ = self.add_relay()
        payload = json.loads(json.dumps(cfg.models.data))
        payload['models'][0]['input_modalities'] = ['text', 'image']
        cfg.models.save(payload)
        payload['models'][0].pop('input_modalities')  # Desktop editor does not submit this hidden field.
        cfg.models.save(payload)
        self.assertEqual(cfg.models.data['models'][0]['input_modalities'], ['text', 'image'])
        payload['models'][0]['input_modalities'] = ['text']
        cfg.models.save(payload)
        self.assertEqual(cfg.models.data['models'][0]['input_modalities'], ['text'])
        payload['models'][0].pop('input_modalities')
        payload['models'][0]['model'] = 'different-text-model'
        cfg.models.save(payload)
        self.assertNotIn('input_modalities', cfg.models.data['models'][0])

    def test_new_endpoint_needs_key_and_https(self):
        cfg = load_character(self.root, 'test')
        with self.assertRaises(SettingsError):
            cfg.models.save({'endpoints': [{'name': 'x', 'base_url': 'https://x.invalid/v1'}]})
        with self.assertRaises(SettingsError):
            cfg.models.save({'endpoints': [{'name': 'x', 'base_url': 'http://x.invalid/v1', 'key': 'sk-1'}]})

    def test_defaults_without_local_file(self):
        cfg = load_character(self.root, 'test')
        self.assertEqual((cfg.provider_name, cfg.provider['model']), ('fake', 'fake-model'))
        self.assertEqual(cfg.background_provider['model'], 'fake-model')
        self.assertEqual(cfg.models.limits(), (Decimal('10'), Decimal('300')))
        self.assertIsNone(cfg.models.public()['use']['delegate'])
        self.assertEqual(cfg.models.chosen('delegate'), cfg.models.chosen('peter'))

    def test_delegate_follows_chat_unless_explicitly_selected(self):
        cfg, model_id = self.add_relay()
        _, name, provider = cfg.models.use('delegate', model_id)
        self.assertEqual((name, provider['model']), ('relay', '[k]fake-sonnet'))
        self.assertEqual(cfg.models.public()['use']['delegate'], model_id)
        self.assertEqual(cfg.models.primary_id('delegate'), model_id)
        cfg.models.use('delegate', '')
        self.assertIsNone(cfg.models.public()['use']['delegate'])
        self.assertEqual(cfg.models.chosen('delegate'), cfg.models.chosen('peter'))
        self.assertTrue(cfg.models.is_authorized(cfg.models.primary_id('peter'), role='delegate'))

    def test_subagent_follows_chat_model_by_default_and_uses_selected_delegate_model(self):
        from dataclasses import replace
        cfg, model_id = self.add_relay()
        chat_cfg = replace(cfg, tools={'enabled': True, 'max_steps': 2, 'tool_groups': ('lab',)})
        from veil.tools.tools_agent import FilesystemTools
        store = Store(self.root / 'data')
        tools = FilesystemTools(self.root, chat_cfg, store)
        chat = Chat(chat_cfg, store, Budget(store), Mock(), tools=tools)
        chat.host_turn.owner_host_turn = True
        try:
            chat.expand_capability('{"groups":["lab"]}')
            names = {schema['function']['name'] for schema in chat.tool_schemas()}
            self.assertNotIn('delegate', names)
            self.assertIn('subagent', names)
            _, _, provider, purpose = chat._subagent_model_choice()
            self.assertEqual((provider['model'], purpose), ('fake-model', 'peter'))
            main_model = chat_cfg.models.chosen('peter')[0]
            chat_cfg.models.use('delegate', model_id)
            _, _, provider, purpose = chat._subagent_model_choice()
            self.assertEqual((provider['model'], purpose), ('[k]fake-sonnet', 'delegate'))
            self.assertEqual(chat_cfg.models.chosen('peter')[0], main_model)
            chat_cfg.models.use('delegate', '')
            _, _, provider, purpose = chat._subagent_model_choice()
            self.assertEqual((provider['model'], purpose), ('fake-model', 'peter'))
        finally:
            chat.host_turn.owner_host_turn = False

    def test_corrupt_existing_config_never_falls_back_or_changes_file(self):
        path = self.root / 'data' / 'test' / 'models.json'
        path.parent.mkdir(parents=True)
        for raw in ('{broken', '[]', '{"models": "bad"}',
                    '{"use": {"peter": "mabcdef"}}',
                    '{"endpoints": [{"name": "broken"}]}'):
            with self.subTest(raw=raw):
                path.write_text(raw, encoding='utf-8')
                with self.assertRaises(UserError):
                    load_character(self.root, 'test')
                self.assertEqual(path.read_text(encoding='utf-8'), raw)
        path.write_text('{"endpoints": [], "models": [], "use": {}, "limits": {}}', encoding='utf-8')
        self.assertEqual(load_character(self.root, 'test').provider['model'], 'fake-model')

    def test_valid_older_model_defaults_are_kept(self):
        path = self.root / 'data' / 'test' / 'models.json'
        path.parent.mkdir(parents=True)
        legacy = {'endpoints': [{'id': 'eabcdef', 'name': 'old', 'base_url': 'https://old.invalid/v1'}],
                  'models': [{'id': 'mabcdef', 'endpoint': 'eabcdef', 'model': 'old-model',
                              'billing': 'tokens', 'input_cny_per_million': '1',
                              'output_cny_per_million': '2'}],
                  'use': {'peter': 'mabcdef'}}
        path.write_text(json.dumps(legacy), encoding='utf-8')
        cfg = load_character(self.root, 'test')
        self.assertEqual(cfg.provider['model'], 'old-model')
        self.assertEqual(cfg.provider['cached_input_cny_per_million'], Decimal('1'))
        self.assertEqual(cfg.provider['max_input_tokens'], 32768)

    def _write_legacy_models(self, use, models=None):
        path = self.root / 'data' / 'test' / 'models.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = {'endpoints': [{'id': 'eabcdef', 'name': 'old', 'base_url': 'https://old.invalid/v1'}],
               'models': models if models is not None else [
                   {'id': 'mabcdef', 'endpoint': 'eabcdef', 'model': 'plain-api', 'label': '普通 API',
                    'billing': 'tokens', 'input_cny_per_million': '1', 'output_cny_per_million': '2'}],
               'use': use, 'limits': {'daily_cny': '30', 'monthly_cny': '600'}}
        path.write_text(json.dumps(raw), encoding='utf-8')
        return path, raw

    def test_unset_glance_keeps_legacy_recipient_until_explicit_change(self):
        self._write_legacy_models({}, models=[{
            'id': 'mabcdef', 'endpoint': 'eabcdef', 'model': 'grok-4.6', 'billing': 'tokens',
            'input_cny_per_million': '1', 'output_cny_per_million': '2',
        }])
        settings = load_character(self.root, 'test').models
        self.assertEqual(settings.chosen('glance')[2]['model'], 'grok-4.6')
        settings.use('glance', FOLLOW_CHAT)
        self.assertEqual(settings.chosen('glance')[0], settings.chosen('peter')[0])

    def test_retired_claude_code_choices_are_migrated_once_with_backup(self):
        path, raw = self._write_legacy_models({
            'peter': 'builtin:claude_agent',
            'autonomy': 'builtin:claude_agent_opus',
            'background': 'builtin:claude_agent_haiku',
            'glance': 'builtin:claude',
            'delegate': 'builtin:claude_agent',
        })
        before = path.read_bytes()
        cfg = load_character(self.root, 'test')
        view = cfg.models.public()
        self.assertEqual(cfg.provider['model'], 'fake-model')
        self.assertEqual(cfg.background_provider['model'], 'fake-model')
        self.assertEqual(view['use']['peter'], 'builtin:fake')
        self.assertEqual(view['use']['background'], 'builtin:fake')
        self.assertEqual(view['use']['autonomy'], FOLLOW_CHAT)
        self.assertEqual(view['use']['glance'], FOLLOW_CHAT)
        self.assertIsNone(view['use']['delegate'])
        self.assertEqual(len(view['endpoints']), 1)
        self.assertEqual(len(view['models']), 3)  # fake, other and the preserved custom API model
        self.assertEqual(view['limits'], {'daily_cny': '30', 'monthly_cny': '600'})
        self.assertIn('Claude Code 专用模型已下线', view['migration_notice'])
        self.assertIn('请重新选择委派模型', view['migration_notice'])
        backup = path.with_name('models.json.cc-removal-backup')
        self.assertTrue(backup.exists())
        self.assertEqual(backup.read_bytes(), before)
        self.assertNotIn('builtin:claude_agent', path.read_text(encoding='utf-8'))
        # A second start does not migrate again, recreate the old models or overwrite a later manual choice.
        cfg.models.use('peter', 'mabcdef')
        self.assertEqual(load_character(self.root, 'test').provider['model'], 'plain-api')
        self.assertEqual(backup.read_bytes(), before)
        again = load_character(self.root, 'test').models.public()
        self.assertEqual(again['use']['peter'], 'mabcdef')
        self.assertNotIn('Claude Code 专用模型已下线；聊天', again['migration_notice'])

    def test_normal_anthropic_api_model_named_claude_is_kept(self):
        toml = TOML + '''
[providers.claude]
model = "claude-api-model"
base_url = "https://claude.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "1"
cached_input_cny_per_million = "1"
output_cny_per_million = "2"
'''
        (self.root / 'characters' / 'test' / 'character.toml').write_text(toml, encoding='utf-8')
        path, _ = self._write_legacy_models({'peter': 'builtin:claude'})
        cfg = load_character(self.root, 'test')
        self.assertEqual(cfg.provider['model'], 'claude-api-model')
        self.assertEqual(cfg.models.public()['use']['peter'], 'builtin:claude')
        self.assertEqual(cfg.models.public()['migration_notice'], '')
        self.assertFalse(path.with_name('models.json.cc-removal-backup').exists())

    def test_custom_api_model_with_claude_in_its_name_is_kept(self):
        models = [{'id': 'mabcdef', 'endpoint': 'eabcdef', 'model': '[k]claude-sonnet-5.5',
                   'label': 'Claude Sonnet API', 'billing': 'tokens',
                   'input_cny_per_million': '1', 'output_cny_per_million': '2'}]
        path, _ = self._write_legacy_models({'peter': 'mabcdef'}, models)
        cfg = load_character(self.root, 'test')
        self.assertEqual(cfg.provider['model'], '[k]claude-sonnet-5.5')
        self.assertEqual(cfg.models.public()['use']['peter'], 'mabcdef')
        self.assertFalse(path.with_name('models.json.cc-removal-backup').exists())

    def test_valid_choices_for_other_roles_survive_cc_migration(self):
        path, _ = self._write_legacy_models({
            'peter': 'builtin:fake',
            'autonomy': 'builtin:claude_agent_haiku',
            'background': 'builtin:other',
            'glance': 'builtin:other',
            'delegate': 'builtin:claude_agent',
        })
        cfg = load_character(self.root, 'test')
        view = cfg.models.public()
        self.assertEqual(view['use']['peter'], 'builtin:fake')
        self.assertEqual(view['use']['background'], 'builtin:other')
        self.assertEqual(view['use']['glance'], 'builtin:other')
        self.assertEqual(view['use']['autonomy'], FOLLOW_CHAT)
        self.assertIsNone(view['use']['delegate'])
        self.assertTrue(path.with_name('models.json.cc-removal-backup').exists())

    def test_stale_cc_provider_in_character_toml_is_not_registered(self):
        toml = TOML + '''
[providers.claude_agent]
kind = "claude_agent"
label = "Claude Code · Sonnet（均衡）"
model = "sonnet"
base_url = "https://claude.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 200000
input_cny_per_million = "1"
cached_input_cny_per_million = "1"
output_cny_per_million = "1"
'''
        (self.root / 'characters' / 'test' / 'character.toml').write_text(toml, encoding='utf-8')
        view = load_character(self.root, 'test').models.public()
        self.assertFalse([item for item in view['models'] if item.get('kind') == 'claude_agent'])

    def test_old_cc_default_provider_falls_back_to_a_normal_api_provider(self):
        toml = TOML.replace('provider = "fake"', 'provider = "claude_agent"') + '''
[providers.claude_agent]
kind = "claude_agent"
label = "Claude Code · Sonnet（均衡）"
model = "sonnet"
max_input_tokens = 200000
'''
        (self.root / 'characters' / 'test' / 'character.toml').write_text(toml, encoding='utf-8')
        cfg = load_character(self.root, 'test')
        self.assertEqual(cfg.provider_name, 'fake')
        self.assertEqual(cfg.provider['model'], 'fake-model')
        self.assertFalse([item for item in cfg.models.public()['models']
                          if item.get('kind') == 'claude_agent'])

    def test_fallback_skips_invalid_provider_and_uses_the_next_valid_one(self):
        toml = '''name = "Test"
provider = "claude_agent"
persona = "persona/test.md"
history_rounds = 20
max_output_tokens = 50
[providers.claude_agent]
kind = "claude_agent"
model = "sonnet"
[providers.broken]
model = "broken-model"
[providers.valid]
model = "valid-model"
base_url = "https://valid.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "1"
cached_input_cny_per_million = "1"
output_cny_per_million = "2"
'''
        (self.root / 'characters' / 'test' / 'character.toml').write_text(toml, encoding='utf-8')
        cfg = load_character(self.root, 'test')
        self.assertEqual(cfg.provider_name, 'valid')
        self.assertEqual(cfg.provider['model'], 'valid-model')

    def test_broken_non_cc_default_provider_still_reports_an_error(self):
        toml = '''name = "Test"
provider = "broken"
persona = "persona/test.md"
history_rounds = 20
max_output_tokens = 50
[providers.broken]
model = "broken-model"
[providers.valid]
model = "valid-model"
base_url = "https://valid.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "1"
cached_input_cny_per_million = "1"
output_cny_per_million = "2"
'''
        (self.root / 'characters' / 'test' / 'character.toml').write_text(toml, encoding='utf-8')
        with self.assertRaises(UserError):
            load_character(self.root, 'test')

    def test_character_without_a_providers_table_starts_in_recovery(self):
        toml = '''name = "Test"
provider = "claude_agent"
persona = "persona/test.md"
history_rounds = 20
max_output_tokens = 50
'''
        (self.root / 'characters' / 'test' / 'character.toml').write_text(toml, encoding='utf-8')
        cfg = load_character(self.root, 'test')
        self.assertTrue(cfg.provider.get('missing'))
        self.assertIsNone(cfg.models.public()['use']['peter'])
        self.assertIn('还没有可用的聊天模型', cfg.models.public()['migration_notice'])

    def test_migration_prefers_a_keyed_custom_model_when_default_key_is_missing(self):
        cfg, model_id = self.add_relay()
        env = self.root / '.env'
        kept = [line for line in env.read_text(encoding='utf-8').splitlines()
                if not line.startswith('FAKE_KEY=')]
        env.write_text('\n'.join(kept) + '\n', encoding='utf-8')
        raw = json.loads(cfg.models.path.read_text(encoding='utf-8'))
        raw['use'] = {'peter': 'builtin:claude_agent', 'background': 'builtin:claude_agent_haiku'}
        cfg.models.path.write_text(json.dumps(raw), encoding='utf-8')

        cfg = load_character(self.root, 'test')
        view = cfg.models.public()
        self.assertEqual(cfg.provider['model'], '[k]fake-sonnet')
        self.assertEqual(cfg.background_provider['model'], '[k]fake-sonnet')
        self.assertEqual(view['use']['peter'], model_id)
        self.assertEqual(view['use']['background'], model_id)
        self.assertIn('已恢复为可用的 API 模型「Sonnet」', view['migration_notice'])
        self.assertNotIn('没有找到已填写 Key', view['migration_notice'])

    def test_migration_does_not_claim_a_model_is_available_when_every_key_is_missing(self):
        (self.root / '.env').write_text('UNRELATED=fake\n', encoding='utf-8')
        path, _ = self._write_legacy_models({
            'peter': 'builtin:claude_agent',
            'background': 'builtin:claude_agent_opus',
        })
        cfg = load_character(self.root, 'test')
        view = cfg.models.public()
        self.assertEqual(cfg.provider['model'], 'fake-model')
        self.assertEqual(view['use']['peter'], 'builtin:fake')
        self.assertIn('没有找到已填写 Key 的 API 模型', view['migration_notice'])
        self.assertIn('暂用「fake-model」', view['migration_notice'])
        self.assertNotIn('已恢复为可用的 API 模型', view['migration_notice'])
        fake = next(item for item in view['models'] if item['id'] == 'builtin:fake')
        self.assertFalse(fake['key_set'])

    def test_saving_settings_keeps_a_missing_key_warning(self):
        (self.root / '.env').write_text('UNRELATED=fake\n', encoding='utf-8')
        cfg = load_character(self.root, 'test')
        cfg.models.save({'endpoints': [], 'models': [],
                         'limits': {'daily_cny': '30', 'monthly_cny': '600'}})
        self.assertIn('缺少 API Key', cfg.models.public()['migration_notice'])

    def test_migration_recovers_when_the_default_model_is_not_available(self):
        other = {'model': 'other-model', 'base_url': 'https://other.invalid/v1',
                 'api_key_env': 'OTHER_KEY', 'thinking': 'enabled', 'max_input_tokens': 6000,
                 'input_cny_per_million': Decimal('1'), 'cached_input_cny_per_million': Decimal('1'),
                 'output_cny_per_million': Decimal('2')}
        (self.root / '.env').write_text('OTHER_KEY=present\n', encoding='utf-8')
        self._write_legacy_models({
            'peter': 'builtin:claude_agent',
            'background': 'builtin:claude_agent_haiku',
        })
        settings = ModelSettings(self.root, 'test', {'other': other}, 'missing-default')
        view = settings.public()
        self.assertEqual(view['use']['peter'], 'builtin:other')
        self.assertEqual(view['use']['background'], 'builtin:other')
        self.assertIn('已恢复为可用的 API 模型「other-model」', view['migration_notice'])

    def test_only_cc_providers_start_without_a_model_and_keep_settings_usable(self):
        toml = '''name = "Test"
provider = "claude_agent"
persona = "persona/test.md"
history_rounds = 20
max_output_tokens = 50
[providers.claude_agent]
kind = "claude_agent"
model = "sonnet"
max_input_tokens = 200000
'''
        (self.root / 'characters' / 'test' / 'character.toml').write_text(toml, encoding='utf-8')
        path = self.root / 'data' / 'test' / 'models.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'use': {'peter': 'builtin:claude_agent',
                                            'background': 'builtin:claude_agent'}}), encoding='utf-8')
        cfg = load_character(self.root, 'test')
        self.assertTrue(cfg.provider.get('missing'))
        view = cfg.models.public()
        self.assertIsNone(view['use']['peter'])
        self.assertIn('没有可用的 API 模型', view['migration_notice'])
        self.assertTrue(path.with_name('models.json.cc-removal-backup').exists())
        from dataclasses import replace
        from veil.core.veil_agent import memory_available
        self.assertFalse(memory_available(replace(cfg, memory={'enabled': True})))
        clients, call = make_model(self.root, cfg)
        with clients, self.assertRaises(UserError):
            call([{'role': 'user', 'content': 'fake'}])
        store = Store(self.root / 'data')
        with self.assertRaises(UserError):
            Chat(cfg, store, Budget(store), Mock()).send('fake')

    def test_saving_first_endpoint_and_model_works_without_a_chat_model(self):
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub

        toml = '''name = "Test"
provider = "claude_agent"
persona = "persona/test.md"
history_rounds = 20
max_output_tokens = 50
[providers.claude_agent]
kind = "claude_agent"
model = "sonnet"
'''
        (self.root / 'characters' / 'test' / 'character.toml').write_text(toml, encoding='utf-8')
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        hub = Hub('Test', ActivityState(store.root / 'test' / 'resident-state.json'),
                  media_root=store.root / 'test' / 'media')
        hub.chat = Chat(cfg, store, Budget(store), Mock())
        limits = {'daily_cny': '30', 'monthly_cny': '600'}
        view = hub.save_models({'endpoints': [{'name': 'relay', 'base_url': 'https://relay.invalid/v1',
                                               'key': 'sk-fake'}], 'models': [], 'limits': limits})
        self.assertEqual(len(view['endpoints']), 1)
        endpoint = view['endpoints'][0]['id']
        view = hub.save_models({
            'endpoints': [{'id': endpoint, 'name': 'relay', 'base_url': 'https://relay.invalid/v1'}],
            'models': [{'endpoint': endpoint, 'model': 'relay-model', 'label': 'Relay',
                        'billing': 'call', 'cny_per_call': '0.06'}],
            'limits': limits})
        self.assertEqual(len(view['models']), 1)
        self.assertIsNone(view['use']['peter'])
        hub.use_model('peter', view['models'][0]['id'])
        self.assertEqual(hub.chat.cfg.provider['model'], 'relay-model')

    def test_make_model_starts_without_a_key_but_the_request_explains_why(self):
        (self.root / '.env').write_text('OTHER_KEY=present\n', encoding='utf-8')
        cfg = load_character(self.root, 'test')
        self.assertEqual(cfg.provider['model'], 'fake-model')
        clients, call = make_model(self.root, cfg)
        with clients, self.assertRaises(UserError) as result:
            call([{'role': 'user', 'content': 'fake'}])
        self.assertIn('API Key', str(result.exception))

    def test_invalid_unrelated_choice_blocks_migration_without_touching_file(self):
        path, raw = self._write_legacy_models({
            'peter': 'builtin:claude_agent',
            'background': 'not-a-model',
        })
        before = path.read_bytes()
        with self.assertRaises(UserError):
            load_character(self.root, 'test')
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(path.with_name('models.json.cc-removal-backup').exists())

    def test_stale_instance_can_reload_and_edit_again(self):
        first = load_character(self.root, 'test')
        second = load_character(self.root, 'test')
        first.models.save(RELAY)
        with self.assertRaisesRegex(SettingsError, '另一个进程'):
            second.models.save(RELAY)
        view = second.models.reload()
        self.assertEqual(view['limits'], {'daily_cny': '30', 'monthly_cny': '600'})
        second.models.use('peter', 'builtin:other')
        self.assertEqual(second.models.public()['use']['peter'], 'builtin:other')

    def test_initialization_and_save_do_not_deadlock(self):
        import threading

        cfg = load_character(self.root, 'test')
        barrier = threading.Barrier(4)
        errors = []

        def init_loop():
            barrier.wait()
            for _ in range(20):
                try:
                    ModelSettings(self.root, 'test', cfg.models.builtins, cfg.provider_name)
                except Exception as exc:
                    errors.append(exc)

        def save_loop():
            barrier.wait()
            for _ in range(20):
                try:
                    with cfg.models.env_lock, cfg.models.lock:
                        cfg.models.save(RELAY)
                except Exception as exc:
                    errors.append(exc)

        def use_loop():
            barrier.wait()
            for _ in range(20):
                try:
                    with cfg.models.env_lock, cfg.models.lock:
                        cfg.models.use('peter', 'builtin:fake')
                except Exception as exc:
                    errors.append(exc)

        init_thread = threading.Thread(target=init_loop, daemon=True)
        save_thread = threading.Thread(target=save_loop, daemon=True)
        use_thread = threading.Thread(target=use_loop, daemon=True)
        for thread in (init_thread, save_thread, use_thread):
            thread.start()
        barrier.wait()
        for thread in (init_thread, save_thread, use_thread):
            thread.join(10)
            self.assertFalse(thread.is_alive(), 'model settings lock deadlocked')
        self.assertEqual(errors, [])

    def test_reload_syncs_chat_provider_to_new_chat_model(self):
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub

        first = load_character(self.root, 'test')
        second = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        hub = Hub('Test', ActivityState(store.root / 'test' / 'resident-state.json'),
                  media_root=store.root / 'test' / 'media')
        hub.chat = Chat(second, store, Budget(store), Mock())
        first.models.use('peter', 'builtin:other')
        hub.refresh_models(reload=True)
        self.assertEqual(hub.models_view['use']['peter'], 'builtin:other')
        self.assertIsNone(hub.chat.pending_model)
        self.assertEqual(hub.chat.cfg.provider['model'], 'other-model')

    def test_model_settings_conflict_reloads_output_only_changes_for_the_next_request(self):
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub

        writer = load_character(self.root, 'test')
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        hub = Hub('Test', ActivityState(store.root / 'test' / 'resident-state.json'))
        hub.busy = False
        seen = []

        import httpx
        from openai import OpenAI

        def transport(request):
            seen.append(json.loads(request.content)['max_tokens'])
            return httpx.Response(200, json={
                'id': 'fixture', 'object': 'chat.completion', 'created': 0, 'model': 'fake-model',
                'choices': [{'index': 0, 'finish_reason': 'stop',
                             'message': {'role': 'assistant', 'content': 'fixture'}}],
                'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}})

        def client(**kwargs):
            kwargs.pop('http_client', None)
            return OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(transport)))

        with patch('openai.OpenAI', side_effect=client):
            clients, model = make_model(self.root, cfg)
            with clients:
                hub.chat = Chat(cfg, store, Budget(store), model)
                writer.models.save({'output_limits': {'chat': 500, 'tools': 800}})
                with self.assertRaisesRegex(SettingsError, '另一个进程'):
                    hub.save_models({'output_limits': {'chat': 300}})
                hub.chat.send('fixture after stale save')
                writer.models.save({'output_limits': {'chat': 650, 'tools': 800}})
                with self.assertRaisesRegex(SettingsError, '另一个进程'):
                    hub.use_model('peter', 'builtin:other')
                hub.chat.send('fixture after stale model switch')
        self.assertEqual(seen, [500, 650])
        self.assertEqual(hub.chat.cfg.provider['model'], 'fake-model')

    def test_stale_instance_cannot_overwrite_newer_models(self):
        first = load_character(self.root, 'test')
        second = load_character(self.root, 'test')
        first.models.save(RELAY)
        before = first.models.path.read_bytes()
        with self.assertRaisesRegex(SettingsError, '另一个进程'):
            second.models.save(RELAY)
        self.assertEqual(first.models.path.read_bytes(), before)
        with self.assertRaisesRegex(SettingsError, '另一个进程'):
            second.models.use('peter', 'builtin:other')
        self.assertEqual(first.models.path.read_bytes(), before)

    def test_key_and_model_transaction_recovers_after_second_write_failure(self):
        cfg = load_character(self.root, 'test')
        initial_env = (self.root / '.env').read_bytes()
        path = cfg.models.path
        original_write = cfg.models._write
        def fail_write(data):
            raise OSError('fictional write failure')
        with patch.object(cfg.models, '_write', side_effect=fail_write):
            with self.assertRaises(OSError):
                cfg.models.save(RELAY)
        self.assertEqual((self.root / '.env').read_bytes(), initial_env)
        self.assertFalse(path.exists())
        self.assertFalse(cfg.models.journal.exists())
        self.assertEqual(load_character(self.root, 'test').provider['model'], 'fake-model')
        cfg.models._write = original_write
        cfg.models.save(RELAY)
        self.assertTrue(path.exists())
        self.assertIn('sk-fake-relay-1234', (self.root / '.env').read_text(encoding='utf-8'))

    def test_env_write_failure_keeps_old_files_and_can_retry(self):
        cfg = load_character(self.root, 'test')
        before = (self.root / '.env').read_bytes()
        with patch.object(cfg.models, '_write_env', side_effect=OSError('fake denied')):
            with self.assertRaises(OSError):
                cfg.models.save(RELAY)
        self.assertEqual((self.root / '.env').read_bytes(), before)
        self.assertFalse(cfg.models.path.exists())
        self.assertFalse(cfg.models.journal.exists())
        cfg.models.save(RELAY)
        self.assertEqual(len(load_character(self.root, 'test').models.public()['endpoints']), 1)

    def test_model_selection_waits_for_both_files_to_finish(self):
        import threading
        cfg = load_character(self.root, 'test')
        env_written = threading.Event()
        finish = threading.Event()
        selected = threading.Event()
        selecting_started = threading.Event()
        errors = []
        original = cfg.models._write
        def paused_write(data):
            env_written.set()
            self.assertTrue(finish.wait(5))
            original(data)
        def save():
            try:
                cfg.models.save(RELAY)
            except Exception as exc:
                errors.append(exc)
        def select():
            selecting_started.set()
            try:
                cfg.models.chosen('peter')
                selected.set()
            except Exception as exc:
                errors.append(exc)
        with patch.object(cfg.models, '_write', side_effect=paused_write):
            saving = threading.Thread(target=save)
            saving.start()
            self.assertTrue(env_written.wait(5))
            selecting = threading.Thread(target=select)
            selecting.start()
            self.assertTrue(selecting_started.wait(5))
            self.assertFalse(selected.wait(0.1))
            finish.set()
            saving.join(5)
            selecting.join(5)
        self.assertFalse(saving.is_alive())
        self.assertFalse(selecting.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(selected.is_set())
        self.assertFalse(cfg.models.journal.exists())

    def test_cleanup_sync_failure_does_not_report_committed_save_as_failed(self):
        cfg = load_character(self.root, 'test')
        from veil.paths import sync_directory

        original = sync_directory
        def fail_cleanup(directory):
            if not cfg.models.journal.exists():
                raise OSError('fictional cleanup sync failure')
            original(directory)
        with patch('veil.core.model_settings.sync_directory', side_effect=fail_cleanup):
            view = cfg.models.save(RELAY)
        self.assertEqual(len(view['endpoints']), 1)
        self.assertEqual(len(load_character(self.root, 'test').models.public()['endpoints']), 1)

    def test_second_instance_model_call_waits_for_shared_env_transaction(self):
        import threading
        first = load_character(self.root, 'test')
        second = load_character(self.root, 'test')
        entered = threading.Event()
        finish = threading.Event()
        called = threading.Event()
        requesting_started = threading.Event()
        errors = []
        original = first.models._write
        def paused_write(data):
            entered.set()
            if not finish.wait(5):
                raise AssertionError('save did not resume')
            original(data)
        def save():
            try:
                first.models.save(RELAY)
            except Exception as exc:
                errors.append(exc)
        def request(call):
            requesting_started.set()
            try:
                call([{'role': 'user', 'content': 'fake'}])
                called.set()
            except Exception as exc:
                errors.append(exc)
        fake = Mock()
        fake.chat.completions.create.return_value.usage.prompt_tokens = 1
        fake.chat.completions.create.return_value.usage.completion_tokens = 1
        fake.chat.completions.create.return_value.choices = [Mock(message=Mock(content='ok'))]
        with patch('openai.OpenAI', return_value=fake):
            _, call = make_model(self.root, second)
            with patch.object(first.models, '_write', side_effect=paused_write):
                saving = threading.Thread(target=save)
                saving.start()
                self.assertTrue(entered.wait(5))
                requesting = threading.Thread(target=request, args=(call,))
                requesting.start()
                self.assertTrue(requesting_started.wait(5))
                self.assertFalse(called.wait(0.1))
                finish.set()
                saving.join(5)
                requesting.join(5)
        self.assertFalse(saving.is_alive())
        self.assertFalse(requesting.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(called.is_set())

    def test_interrupted_save_rolls_back_on_restart(self):
        cfg = load_character(self.root, 'test')
        initial_env = (self.root / '.env').read_bytes()
        import base64
        record = {'state': 'prepared', 'env': base64.b64encode(initial_env).decode('ascii'), 'models': None}
        from veil.paths import atomic_write_bytes

        atomic_write_bytes(cfg.models.journal, json.dumps(record).encode())
        (self.root / '.env').write_text('FAKE_KEY=half-new\n', encoding='utf-8')
        cfg.models.path.parent.mkdir(parents=True, exist_ok=True)
        cfg.models.path.write_text('{"use": {"peter": "mabcdef"}}', encoding='utf-8')
        restarted = load_character(self.root, 'test')
        self.assertEqual((self.root / '.env').read_bytes(), initial_env)
        self.assertFalse(cfg.models.path.exists())
        self.assertFalse(cfg.models.journal.exists())
        self.assertEqual(restarted.provider['model'], 'fake-model')

    def test_peter_and_background_pick_separately_and_survive_restart(self):
        cfg, model_id = self.add_relay()
        cfg.models.use('peter', model_id)
        cfg.models.use('background', 'builtin:other')
        cfg = load_character(self.root, 'test')
        self.assertEqual((cfg.provider_name, cfg.provider['model']), ('relay', '[k]fake-sonnet'))
        self.assertEqual(cfg.provider['max_input_tokens'], 64000)
        self.assertEqual(cfg.background_provider['model'], 'other-model')
        self.assertEqual(background_cfg(cfg).provider['model'], 'other-model')
        self.assertEqual(cfg.models.limits(), (Decimal('30'), Decimal('600')))

    def test_deleted_model_falls_back_to_character_default(self):
        cfg, model_id = self.add_relay()
        cfg.models.use('peter', model_id)
        cfg.models.save({'endpoints': [], 'models': [], 'limits': {}})
        self.assertNotIn('VEIL_KEY_', (self.root / '.env').read_text(encoding='utf-8'))
        cfg = load_character(self.root, 'test')
        self.assertEqual(cfg.provider['model'], 'fake-model')

    def test_per_call_price_is_charged_flat(self):
        cfg, model_id = self.add_relay()
        cfg.models.use('peter', model_id)
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        budget = Budget(store)
        model = Mock(return_value=('A fictional reply', 30000, 40, 0))
        Chat(cfg, store, budget, model).send('虚构消息')
        settles = [row for row in store.read('costs.jsonl') if row['type'] == 'settle']
        self.assertEqual([Decimal(row['amount']) for row in settles], [Decimal('0.06')])
        stamp = budget.clock()
        for request_id, accounting in [('not-sent', 'request-not-sent'), ('translation', 'bubble-translation')]:
            store.append('costs.jsonl', {'type': 'reserve', 'id': request_id, 'period': stamp,
                                        'model': 'excluded-model', 'accounting': accounting, 'amount': '1'})
            store.append('costs.jsonl', {'type': 'settle', 'id': request_id,
                                        'accounting': accounting, 'amount': '0'})
        self.assertEqual(budget.cost_lines(stamp=stamp)[2], '今天按模型：[k]fake-sonnet ¥0.0600（1 次）')

    def test_background_route_and_charge_are_frozen_until_the_next_request(self):
        from veil.core.model_settings import request_config
        cfg, relay = self.add_relay()
        store = Store(self.root / 'data')
        budget = Budget(store)
        calls = []

        def model(*args, **kwargs):
            calls.append(kwargs['_provider']['model'])
            if len(calls) == 1:
                cfg.models.use('background', relay)
            return 'OK', 100, 20, 0

        model.raw = lambda *a, **kw: model(*a, **kw)
        for _ in range(2):
            budget.request_model(request_config(cfg, 'background', 256), model,
                                 [{'role': 'user', 'content': 'test'}], role='background',
                                 category='memory', accounting='memory')
        self.assertEqual(calls, ['fake-model', '[k]fake-sonnet'])
        charges = [Decimal(r['amount']) for r in store.read('costs.jsonl') if r['type'] == 'settle']
        self.assertEqual(charges, [Decimal('0.00036'), Decimal('0.06')])
        self.assertEqual(budget.totals()[2], 0)

    def test_switch_applies_on_next_request_and_hits_the_relay(self):
        cfg, model_id = self.add_relay()
        requests = []

        import httpx
        from openai import OpenAI

        def transport(request):
            requests.append((str(request.url), request.headers['authorization'], json.loads(request.content)))
            return httpx.Response(200, json={
                'id': 'fake', 'object': 'chat.completion', 'created': 0, 'model': 'm',
                'choices': [{'index': 0, 'finish_reason': 'stop',
                             'message': {'role': 'assistant', 'content': '模拟回复'}}],
                'usage': {'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120}})

        def factory(**kwargs):
            kwargs.pop('http_client', None)
            return OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(transport)))

        store = Store(self.root / 'data')
        with patch('openai.OpenAI', side_effect=factory):
            clients, model = make_model(self.root, cfg)
            with clients:
                chat = Chat(cfg, store, Budget(store), model)
                chat.send('第一句')
                first_settlement = [row for row in store.read('costs.jsonl')
                                    if row.get('type') == 'settle' and 'prompt_tokens' in row][-1]
                self.assertIs(first_settlement['cache_reported'], False)
                _, name, provider = cfg.models.use('peter', model_id)
                chat.switch_model(name, provider)
                chat.send('第二句')
        self.assertTrue(requests[0][0].startswith('https://example.invalid/v1/'))
        self.assertEqual(requests[0][1], 'Bearer fake')
        self.assertTrue(requests[1][0].startswith('https://relay.invalid/v1/'))
        self.assertEqual(requests[1][1], 'Bearer sk-fake-relay-1234')
        self.assertEqual(requests[1][2]['model'], '[k]fake-sonnet')
        self.assertNotIn('thinking', requests[1][2])
        self.assertIn('model "[k]fake-sonnet"', requests[1][2]['messages'][1]['content'])
        models = [row['model'] for row in store.read('costs.jsonl') if row['type'] == 'reserve']
        self.assertEqual(models, ['fake-model', '[k]fake-sonnet'])

    def test_limits_only_save_keeps_configuration_and_selection(self):
        # Ticket 456 review: the budget workspace posts only limits; it must not wipe the rest.
        cfg, model_id = self.add_relay()
        cfg.models.use('peter', model_id)
        before = cfg.models.public()
        view = cfg.models.save({'limits': {'daily_cny': '11', 'monthly_cny': '26'}})
        self.assertEqual(['relay'], [row['name'] for row in view['endpoints']])
        self.assertIn(model_id, [row['id'] for row in view['models']])
        self.assertEqual(model_id, view['use']['peter'])
        self.assertEqual({'daily_cny': '11', 'monthly_cny': '26'}, view['limits'])
        self.assertEqual([row['id'] for row in before['endpoints']], [row['id'] for row in view['endpoints']])
        self.assertIn('sk-fake-relay-1234', (self.root / '.env').read_text(encoding='utf-8'))

    def test_limits_are_validated(self):
        cfg = load_character(self.root, 'test')
        with self.assertRaises(SettingsError):
            cfg.models.save({'limits': {'daily_cny': '50', 'monthly_cny': '20'}})
        with self.assertRaises(SettingsError):
            cfg.models.save({'limits': {'daily_cny': 'abc'}})

    def test_advanced_options_and_presets_persist_and_reject_credentials(self):
        cfg = load_character(self.root, 'test')
        options = {'temperature': 0.4, 'top_p': 0.8, 'max_tokens': 30,
                   'extra_body': {'vendor_mode': 'fast', 'thinking': {'budget_tokens': 500}}, 'extra_headers': {'X-Route': 'test'}}
        view = cfg.models.save({'request_options': {'peter': options}, 'presets': {'日常': options}})
        self.assertEqual(view['request_options']['peter'], options)
        self.assertEqual(load_character(self.root, 'test').models.public()['presets']['日常'], options)
        for invalid in ({'max_tokens': 2000001}, {'temperature': 3}, {'reasoning_effort': 'made-up'},
                        {'extra_body': {'api_key': 'oops'}}, {'extra_body': {'n': 3}},
                        {'extra_body': {'thinking': {'api_key': 'oops'}}},
                        {'extra_body': {'thinking': {'budget_tokens': 'not an int'}}},
                        {'extra_headers': {'Authorization': 'Bearer secret'}}):
            with self.subTest(invalid=invalid), self.assertRaises(SettingsError):
                cfg.models.save({'request_options': {'peter': invalid}})
        cfg.models.save({'request_options': {}})
        self.assertEqual(load_character(self.root, 'test').models.public()['request_options'], {})

    def test_legacy_tool_mark_does_not_break_model_settings(self):
        cfg = load_character(self.root, 'test')
        cfg.models.save({'builtin_overrides': {'fake': {'model': 'fixture-model'}}})
        path = self.root / 'data' / 'test' / 'models.json'
        raw = json.loads(path.read_text(encoding='utf-8'))
        raw['builtin_overrides']['fake']['supports_tools'] = False
        path.write_text(json.dumps(raw), encoding='utf-8')
        old_file = path.read_bytes()

        reopened = load_character(self.root, 'test')
        view = reopened.models.public()
        self.assertEqual(view['builtin_overrides']['fake'], {'model': 'fixture-model'})
        self.assertTrue(all('supports_tools' not in model for model in view['models']))
        self.assertEqual(path.read_bytes(), old_file)
        with self.assertRaises(SettingsError):
            reopened.models.save({'builtin_overrides': {'fake': {'supports_tools': False}}})
        reopened.models.save({'limits': {'daily_cny': '11'}})
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['builtin_overrides'],
                         {'fake': {'model': 'fixture-model'}})

    def test_builtin_model_and_reply_limits_are_editable_and_survive_restart(self):
        cfg = load_character(self.root, 'test')
        before = cfg.models.public()
        builtin = next(row for row in before['models'] if row['id'] == 'builtin:fake')
        self.assertEqual(builtin['max_input_tokens'], 6000)
        self.assertEqual(before['output_limits']['chat'], 50)
        edited = {'model': 'fake-large', 'base_url': 'https://relay.invalid/v1',
                  'thinking': 'disabled', 'max_input_tokens': 120000, 'max_output_tokens': 12000,
                  'input_cny_per_million': '3', 'cached_input_cny_per_million': '1',
                  'output_cny_per_million': '9', 'reasoning_field': 'reasoning',
                  'input_modalities': ['text', 'image']}
        view = cfg.models.save({'builtin_overrides': {'fake': edited},
                                'builtin_keys': {'fake': 'sk-isolated-test-key'},
                                'output_limits': {'chat': 4096, 'tools': 6000}})
        self.assertEqual(view['output_limits'], {'chat': 4096, 'tools': 6000})
        self.assertNotIn('sk-isolated-test-key', (self.root / 'data' / 'test' / 'models.json').read_text(encoding='utf-8'))
        self.assertNotIn('sk-isolated-test-key', json.dumps(view))
        self.assertIn('FAKE_KEY', (self.root / '.env').read_text(encoding='utf-8'))
        self.assertIn('sk-isolated-test-key', (self.root / '.env').read_text(encoding='utf-8'))
        restarted = load_character(self.root, 'test')
        self.assertEqual(restarted.max_output_tokens, 4096)
        self.assertEqual(restarted.provider['model'], 'fake-large')
        self.assertEqual(restarted.provider['base_url'], 'https://relay.invalid/v1')
        self.assertEqual(restarted.provider['max_input_tokens'], 120000)
        self.assertEqual(restarted.provider['output_cny_per_million'], Decimal(9))
        self.assertEqual(restarted.provider['api_key_env'], 'FAKE_KEY')
        self.assertEqual(restarted.provider['reasoning_field'], 'reasoning')
        self.assertEqual(restarted.provider['input_modalities'], ['text', 'image'])
        for bad in ({'max_input_tokens': 0}, {'base_url': 'http://unsafe.invalid'},
                    {'api_key_env': 'OTHER_KEY'}, {'cached_input_cny_per_million': '99'},
                    {'reasoning_field': 'unknown'}, {'input_modalities': ['image']}):
            with self.subTest(bad=bad), self.assertRaises(SettingsError):
                restarted.models.save({'builtin_overrides': {'fake': bad}})
        restarted.models.save({'builtin_overrides': {}, 'output_limits': {}})
        reset = load_character(self.root, 'test')
        self.assertEqual(reset.provider['model'], 'fake-model')
        self.assertEqual(reset.max_output_tokens, 50)

    def test_builtin_limits_apply_to_live_chat_budget_and_next_request(self):
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        hub = Hub('Test', ActivityState(store.root / 'test' / 'resident-state.json'),
                  media_root=store.root / 'test' / 'media')
        hub.chat = Chat(cfg, store, Budget(store), Mock())
        hub.busy = False
        hub.save_models({'output_limits': {'chat': 4000, 'tools': 6000},
                         'builtin_overrides': {'fake': {'max_input_tokens': 120000,
                                                        'max_output_tokens': 12000,
                                                        'output_cny_per_million': '9'}}})
        hub.chat._apply_pending_model()
        self.assertEqual(hub.chat.cfg.max_output_tokens, 4000)
        self.assertEqual(hub.chat.cfg.provider['max_input_tokens'], 120000)
        self.assertEqual(hub.chat.cfg.provider['output_cny_per_million'], Decimal(9))
        request_id, amount = hub.chat.budget.reserve(hub.chat.cfg)
        self.assertGreater(amount, Decimal('0.27'))
        self.assertTrue(request_id)
        import httpx
        from openai import OpenAI
        requests = []

        def transport(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={
                'id': 'fake', 'object': 'chat.completion', 'created': 0, 'model': 'm',
                'choices': [{'index': 0, 'finish_reason': 'stop',
                             'message': {'role': 'assistant', 'content': '模拟回复'}}],
                'usage': {'prompt_tokens': 10, 'completion_tokens': 2, 'total_tokens': 12}})

        def factory(**kwargs):
            kwargs.pop('http_client', None)
            return OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(transport)))

        with patch('openai.OpenAI', side_effect=factory):
            clients, model = make_model(self.root, hub.chat.cfg)
            with clients:
                model([{'role': 'user', 'content': 'test'}])
        self.assertEqual(requests[0]['max_tokens'], 4000)
        _, name, provider = cfg.models.use('peter', 'builtin:other')
        hub.chat.switch_model(name, provider)
        hub.chat._apply_pending_model()
        self.assertEqual(hub.chat.cfg.max_output_tokens, 4000)
        hub.save_models({'output_limits': {'chat': 500, 'tools': 800}})
        hub.chat._apply_pending_model()
        restarted = load_character(self.root, 'test')
        self.assertEqual(restarted.max_output_tokens, 500)
        self.assertEqual(hub.chat.cfg.max_output_tokens, restarted.max_output_tokens)

    def test_background_builtin_uses_its_own_output_limit(self):
        cfg = load_character(self.root, 'test')
        cfg.models.save({'builtin_overrides': {'other': {'max_output_tokens': 3000}}})
        cfg.models.use('background', 'builtin:other')
        restarted = load_character(self.root, 'test')
        from veil.core.veil_agent import background_cfg
        self.assertEqual(restarted.max_output_tokens, 50)
        self.assertEqual(background_cfg(restarted).max_output_tokens, 3000)

    def test_advanced_options_reach_the_selected_purpose_request(self):
        import httpx
        from openai import OpenAI
        from veil.brain.experience_memory import ExperienceMemory, load_settings
        cfg = load_character(self.root, 'test')
        cfg.models.save({'request_options': {'peter': {'temperature': 0.3, 'top_p': 0.9,
            'max_tokens': 25, 'reasoning_effort': 'xhigh', 'extra_body': {'vendor_mode': 'fast'},
            'extra_headers': {'X-Route': 'local'}}, 'background': {'temperature': 0.7}}})
        seen = []

        def transport(request):
            seen.append((request.headers.get('x-route'), json.loads(request.content)))
            return httpx.Response(200, json={
                'id': 'fake', 'object': 'chat.completion', 'created': 0, 'model': 'm',
                'choices': [{'index': 0, 'finish_reason': 'stop',
                             'message': {'role': 'assistant', 'content': '模拟回复'}}],
                'usage': {'prompt_tokens': 10, 'completion_tokens': 2, 'total_tokens': 12}})

        def factory(**kwargs):
            kwargs.pop('http_client', None)
            return OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(transport)))

        with patch('openai.OpenAI', side_effect=factory):
            clients, model = make_model(self.root, cfg)
            with clients:
                model([{'role': 'user', 'content': 'test'}])
                model([{'role': 'user', 'content': 'test'}], _purpose='background')
                model([{'role': 'user', 'content': 'test'}], _purpose='background', max_tokens=777)
                store = Store(self.root / 'data')
                experience = ExperienceMemory(cfg, store, Budget(store), model, 'test/chat.jsonl',
                                              None, load_settings(None))
                experience._request([{'role': 'user', 'content': 'tidy'}], 'test')
        self.assertEqual(seen[0][0], 'local')
        self.assertEqual((seen[0][1]['temperature'], seen[0][1]['top_p'], seen[0][1]['max_tokens']),
                         (0.3, 0.9, 25))
        self.assertEqual(seen[0][1]['vendor_mode'], 'fast')
        self.assertEqual(seen[0][1]['reasoning_effort'], 'xhigh')
        self.assertEqual(seen[1][1]['temperature'], 0.7)
        self.assertNotIn('vendor_mode', seen[1][1])
        self.assertNotIn('reasoning_effort', seen[1][1])
        self.assertEqual(seen[2][1]['max_tokens'], 777)
        tidy_header, tidy_body = seen[3]
        self.assertEqual(tidy_header, 'local')
        self.assertEqual(tidy_body['model'], seen[0][1]['model'])
        self.assertEqual(tidy_body['max_tokens'], 25)
        self.assertEqual(tidy_body['vendor_mode'], 'fast')

    def test_activity_category_caps_survive_switch_and_restart(self):
        from veil.core.veil_agent import ActivityState
        path = self.root / 'data' / 'test' / 'resident-state.json'
        state = ActivityState(path)
        state.set_budget_limits({'autonomy': '3.5', 'glance': '0.25'})
        state.set(True)
        restarted = ActivityState(path)
        self.assertEqual(restarted.budget_limit('autonomy', Decimal(2)), Decimal('3.5'))
        self.assertEqual(restarted.budget_limit('glance', Decimal(1)), Decimal('0.25'))
        with self.assertRaises(UserError):
            restarted.set_budget_limits({'autonomy': '-1', 'glance': '0.25'})


    def test_settings_page_requests_save_switch_and_never_return_the_key(self):
        import socket
        import urllib.error
        import urllib.request
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub, start_server
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        hub = Hub('Test', ActivityState(store.root / 'test' / 'resident-state.json'),
                  media_root=store.root / 'test' / 'media')
        hub.chat = Chat(cfg, store, Budget(store), Mock(return_value=('A fictional reply', 100, 20, 10)))
        hub.background_running = cfg.models.chosen('background')[0]
        hub.refresh_models()
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        server = start_server(hub, 'fake-token', port)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def call(path, body=None):
            request = urllib.request.Request(f'http://127.0.0.1:{port}{path}',
                headers={'X-Token': 'fake-token', 'Content-Type': 'application/json'},
                data=None if body is None else json.dumps(body).encode())
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read() or b'{}')

        status, data = call('/api/models', {'endpoints': [{'name': 'relay', 'base_url': 'ftp://x'}]})
        self.assertEqual(status, 400)
        self.assertIn('https://', data['message'])
        status, data = call('/api/models', RELAY)
        self.assertEqual(status, 200)
        endpoint = data['models']['endpoints'][0]['id']
        import httpx
        with patch('httpx.get', return_value=httpx.Response(200, json={'data': [{'id': '[k]fake-sonnet'}]})):
            status, fetched = call('/api/models/fetch', {'endpoint_id': endpoint})
        self.assertEqual((status, fetched['ok']), (200, True))
        self.assertEqual([m['id'] for m in fetched['models']], ['[k]fake-sonnet'])
        status, data = call('/api/models', {
            'endpoints': [{'id': endpoint, 'name': 'relay', 'base_url': 'https://relay.invalid/v1'}],
            'models': [{'endpoint': endpoint, 'model': '[k]fake-sonnet', 'billing': 'call', 'cny_per_call': '0.06'}],
            'limits': {'daily_cny': '30', 'monthly_cny': '600'}})
        self.assertEqual(status, 200)
        self.assertEqual((hub.chat.budget.daily, hub.chat.budget.monthly), (Decimal('30'), Decimal('600')))
        model_id = next(m['id'] for m in data['models']['models'] if not m['builtin'])
        status, data = call('/api/models/use', {'role': 'peter', 'model': model_id})
        self.assertEqual((status, data['models']['use']['peter']), (200, model_id))
        self.assertEqual(hub.chat.cfg.provider['model'], '[k]fake-sonnet')
        status, data = call('/api/models/use', {'role': 'background', 'model': model_id})
        self.assertFalse(data['models']['background_restart'])
        self.assertEqual(hub.chat.cfg.background_provider['model'], '[k]fake-sonnet')
        status, events = call('/api/events?after=0')
        self.assertEqual(events['models']['use']['peter'], model_id)
        self.assertNotIn('sk-fake-relay-1234', json.dumps(events))

    def test_fetch_models_from_relay_returns_sorted_ids_and_redacts_errors(self):
        import httpx
        cfg = load_character(self.root, 'test')
        view = cfg.models.save({'endpoints': [{'name': 'relay', 'base_url': 'https://relay.invalid/v1',
                                               'key': 'sk-secret-key-9999'}], 'models': []})
        endpoint_id = view['endpoints'][0]['id']
        seen = {}

        def fake_get(url, headers=None, timeout=None, follow_redirects=None):
            seen['url'] = url
            seen['auth'] = headers.get('Authorization')
            seen['follow_redirects'] = follow_redirects
            return httpx.Response(200, json={
                'object': 'list',
                'data': [
                    {'id': 'gpt-5-mini', 'owned_by': 'openai',
                     'context_window': 1_048_576, 'max_output_tokens': 48_576},
                    {'id': '[k]claude-sonnet-5.5', 'owned_by': 'anthropic',
                     'context_window': 1_000_000},
                    {'id': 'gpt-5-mini', 'owned_by': 'openai'},
                ],
            })

        with patch('httpx.get', side_effect=fake_get):
            models = cfg.models.fetch_models(endpoint_id=endpoint_id)
        self.assertEqual(seen['url'], 'https://relay.invalid/v1/models')
        self.assertEqual(seen['auth'], 'Bearer sk-secret-key-9999')
        self.assertIs(seen['follow_redirects'], False)
        self.assertEqual(models, [
            {'id': '[k]claude-sonnet-5.5', 'owned_by': 'anthropic'},
            {'id': 'gpt-5-mini', 'owned_by': 'openai', 'max_input_tokens': 1_000_000, 'max_output_tokens': 48_576},
        ])

        with patch('httpx.get', return_value=httpx.Response(404, text='not found')):
            with self.assertRaisesRegex(SettingsError, '不支持 /models'):
                cfg.models.fetch_models(endpoint_id=endpoint_id)

    def test_fetch_models_does_not_reuse_saved_key_for_an_edited_url(self):
        import httpx
        models = load_character(self.root, 'test').models
        view = models.save({'endpoints': [{'name': 'relay', 'base_url': 'https://relay.invalid/v1',
                                          'key': 'fixture-old-key'}], 'models': []})
        endpoint_id = view['endpoints'][0]['id']
        with patch('httpx.get', return_value=httpx.Response(200, json={'data': [{'id': 'model-a'}]})) as get:
            with self.assertRaisesRegex(SettingsError, '接口地址已变更'):
                models.fetch_models(endpoint_id=endpoint_id, base_url='https://other.invalid/v1')
            get.assert_not_called()

            changed_endpoint = {'id': endpoint_id, 'name': 'relay', 'base_url': 'https://other.invalid/v1'}
            with self.assertRaisesRegex(SettingsError, '接口地址已变更'):
                models.save({'endpoints': [changed_endpoint], 'models': []})
            self.assertEqual(models.public()['endpoints'][0]['base_url'], 'https://relay.invalid/v1')

            models.fetch_models(endpoint_id=endpoint_id, base_url='https://relay.invalid/v1/models')
            self.assertEqual(get.call_args.kwargs['headers']['Authorization'], 'Bearer fixture-old-key')

            models.fetch_models(endpoint_id=endpoint_id, base_url='https://other.invalid/v1',
                                key='fixture-new-key')
            self.assertEqual(get.call_args.args[0], 'https://other.invalid/v1/models')
            self.assertEqual(get.call_args.kwargs['headers']['Authorization'], 'Bearer fixture-new-key')

    def test_separate_autonomy_model_uses_its_own_output_limit(self):
        cfg = load_character(self.root, 'test')
        cfg.models.save({
            'builtin_overrides': {
                'fake': {'max_output_tokens': 12000},
                'other': {'max_output_tokens': 2400},
            },
            'use': {'peter': 'builtin:fake', 'autonomy': 'builtin:other'},
        })
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        seen_limits = []

        def fake_model(messages, **kwargs):
            seen_limits.append(chat.cfg.max_output_tokens)
            return ('done', 10, 5, 0)

        chat = Chat(cfg, store, Budget(store), fake_model)
        self.assertEqual(chat.cfg.max_output_tokens, 12000)
        chat.send('wake', autonomy=True)
        self.assertEqual(seen_limits, [2400])
        self.assertEqual(chat.cfg.max_output_tokens, 12000)

    def test_saving_endpoint_while_busy_does_not_reject_unchanged_effective_output_limits(self):
        from veil.server.web_agent import Hub
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        hub = Hub('Test', None, data_root=self.root / 'data', config_root=self.root)
        hub.chat = Chat(cfg, store, Budget(store), Mock())
        hub.busy = True
        view = cfg.models.public()
        result = hub.save_models({
            'endpoints': [{'name': 'relay', 'base_url': 'https://relay.invalid/v1', 'key': 'sk-relay-999'}],
            'models': [],
            'use': view['use'],
            'limits': view['limits'],
            'request_options': view['request_options'],
            'presets': view['presets'],
            'builtin_overrides': view['builtin_overrides'],
            'output_limits': view['output_limits'],
        })
        self.assertEqual(len(result['endpoints']), 1)


if __name__ == '__main__':
    unittest.main()


class ProviderErrorTests(unittest.TestCase):
    def test_failure_says_status_and_logs_redacted_detail(self):
        import tempfile as _tempfile
        from veil.core.agent_types import UserError
        tmp = _tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'characters' / 'test').mkdir(parents=True)
        (root / 'persona').mkdir()
        (root / 'persona' / 'test.md').write_text('Fictional', encoding='utf-8')
        (root / 'characters' / 'test' / 'character.toml').write_text(TOML, encoding='utf-8')
        cfg = load_character(root, 'test')
        store = Store(root / 'data')

        class FakeStatusError(Exception):
            status_code = 401
            message = 'Invalid token sk-abcdef123456 for model'

        chat = Chat(cfg, store, Budget(store), Mock(side_effect=FakeStatusError()))
        with self.assertRaises(UserError) as result:
            chat.send('虚构消息')
        self.assertIn('HTTP 401', str(result.exception))
        self.assertNotIn('Invalid token', str(result.exception))
        rows = store.read('test/provider-errors.jsonl')
        self.assertEqual(rows[0]['status'], 401)
        self.assertIn('sk-***', rows[0]['detail'])
        self.assertNotIn('abcdef123456', rows[0]['detail'])

