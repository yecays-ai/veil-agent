"""B5-2 regression tests: config read/write consolidation across UI, runtime, ledger, and restart."""
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from openai import OpenAI

from veil.autonomy.autonomy import AutonomyController
from veil.autonomy.glance import GlanceController
from veil.brain.brain_p4_api import consolidation_status, set_consolidation_settings
from veil.brain.cognitive_consolidation import CognitiveConsolidator
from veil.chat import tool_schemas as chat_tools
from veil.core.agent_types import BudgetExceeded, UserError
from veil.core.budget import ActivityState, Budget
from veil.core.character_config import load_character
from veil.core.config_registry import config_overview
from veil.core.model_settings import SettingsError
from veil.core.veil_agent import Chat, Store, make_model
from veil.server.web_agent import Hub

CHAR_TOML = """
name = "Probe"
persona = "persona/probe.md"
provider = "alpha"
max_output_tokens = 1024

[providers.alpha]
label = "Alpha"
model = "alpha-model"
base_url = "https://example.invalid/v1"
api_key_env = "ALPHA_API_KEY"
max_input_tokens = 128000
input_cny_per_million = "1"
cached_input_cny_per_million = "0.5"
output_cny_per_million = "2"

[providers.beta]
label = "Beta"
model = "beta-model"
base_url = "https://example.invalid/v1"
api_key_env = "BETA_API_KEY"
max_input_tokens = 128000
input_cny_per_million = "1"
cached_input_cny_per_million = "0.5"
output_cny_per_million = "2"

[autonomy]
interval_minutes = 60
daily_budget_cny = "2"
daily_max_runs = 4
quiet_hours = "23:00-07:00"

[glance]
enabled = true
daily_budget_cny = "1"
min_interval_minutes = 15
max_interval_minutes = 40
idle_seconds = 300
max_steps = 4
""".strip() + "\n"


def _setup_workspace(root: Path):
    (root / 'characters' / 'probe').mkdir(parents=True)
    (root / 'persona').mkdir(parents=True)
    (root / 'characters' / 'probe' / 'character.toml').write_text(CHAR_TOML, encoding='utf-8')
    (root / 'persona' / 'probe.md').write_text('Probe soul.\n', encoding='utf-8')
    (root / '.env').write_text(
        'ALPHA_API_KEY=sk-alpha-12345678\nBETA_API_KEY=sk-beta-87654321\n',
        encoding='utf-8',
    )


def _fake_openai(seen, *, on_request=None):
    def transport(request):
        body = json.loads(request.content)
        seen.append({'model': body.get('model'), 'max_tokens': body.get('max_tokens')})
        if on_request is not None:
            on_request(body)
        return httpx.Response(200, json={
            'id': 'b5-2-resp', 'object': 'chat.completion', 'created': 0,
            'model': body.get('model', 'alpha-model'),
            'choices': [{'index': 0, 'finish_reason': 'stop',
                         'message': {'role': 'assistant', 'content': 'ok'}}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120},
        })

    def client(**kwargs):
        kwargs.pop('http_client', None)
        return OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(transport)))

    return client


def _boot(root: Path, *, acceptance_limits=None, bind_budget=True):
    store = Store(root / 'data')
    budget = Budget(store, clock=lambda: '2026-12-07T12:00:00+08:00')
    cfg = load_character(root, 'probe')
    budget.autonomy_daily = cfg.autonomy['daily_budget_cny']
    if cfg.glance:
        budget.glance_daily = cfg.glance['daily_budget_cny']
    if bind_budget:
        budget.bind_model_settings(cfg.models, acceptance_limits=acceptance_limits)
    clients, model = make_model(root, cfg)
    chat = Chat(cfg, store, budget, model)
    activity = ActivityState(store.root / cfg.id / 'resident-state.json')
    hub = Hub(cfg.name, activity, media_root=store.root / cfg.id / 'media',
              data_root=store.root, config_root=root)
    hub.acceptance_limits = acceptance_limits
    hub.chat = chat
    hub.activity.bind(chat)
    hub.activity_transition = lambda enabled: chat_tools.set_activity_enabled(chat, hub.activity, enabled)
    chat.activity_enabled = hub.activity.enabled
    hub.autonomy = AutonomyController(chat, hub)
    hub.glance = GlanceController(chat, hub)
    hub.refresh_models()
    return store, budget, cfg, clients, chat, hub


class ConfigConsolidationB5Tests(unittest.TestCase):
    def test_two_dream_settings_writers_cannot_both_apply_the_same_revision(self):
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            cfg = SimpleNamespace(id='fixture')
            store = Store(tmp)
            chat = SimpleNamespace(cfg=cfg, store=store, budget=Budget(store), model=None, profile=None, memory=None)
            first, second = CognitiveConsolidator(chat), CognitiveConsolidator(chat)
            start = threading.Barrier(2)

            def save(actor, hours):
                start.wait(timeout=5)
                return actor.update_settings({'interval_hours': hours}, expected_revision=1)

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [pool.submit(save, actor, hours) for actor, hours in ((first, 6), (second, 12))]
                accepted, conflict = sorted((job.result(timeout=10) for job in results),
                                            key=lambda x: not x['ok'])
            self.assertTrue(accepted['ok'])
            self.assertEqual(conflict['status_code'], 409)
            self.assertEqual(accepted['settings_revision'], 2)
            self.assertEqual(conflict['settings_revision'], 2)
            self.assertEqual(first.settings(), conflict['settings'])
            self.assertEqual(accepted['settings'], conflict['settings'])

    def test_ui_roles_use_the_latest_route_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _setup_workspace(root)
            seen = []
            def check_shared_model(body):
                if len(seen) == 2:
                    self.assertEqual(body['model'], 'alpha-model')
                    self.assertEqual(chat.cfg.provider['model'], 'beta-model')
                    self.assertIs(chat.cfg, cfg)

            with patch('openai.OpenAI', side_effect=_fake_openai(seen, on_request=check_shared_model)):
                _, budget, cfg, clients, chat, hub = _boot(root)
                with clients:
                    hub.use_model('peter', 'builtin:beta')
                    with budget.autonomous(cfg.id):
                        chat.send('Follow the chat route', autonomy=True)
                    hub.use_model('autonomy', 'builtin:alpha')
                    with budget.autonomous(cfg.id):
                        chat.send('Use a dedicated route', autonomy=True)
                    chat.send('Remain on chat route')
                    self.assertEqual([r['model'] for r in seen], ['beta-model', 'alpha-model', 'beta-model'])

                    for direct in (False, True):
                        with self.subTest(direct=direct):
                            switch = cfg.models.use if direct else hub.use_model
                            switch('peter', 'builtin:alpha')
                            chat.send('Latest selection wins')
                            self.assertEqual(seen[-1]['model'], 'alpha-model')
                    hub.use_model('peter', 'builtin:beta')

                _, budget, cfg, clients, chat, hub = _boot(root)
                with clients:
                    self.assertEqual(hub.models_view['use']['peter'], 'builtin:beta')
                    self.assertEqual(hub.models_view['use']['autonomy'], 'builtin:alpha')
                    chat.send('After restart')
                    with budget.autonomous(cfg.id):
                        chat.send('Wake after restart', autonomy=True)
                    self.assertEqual([r['model'] for r in seen[-2:]], ['beta-model', 'alpha-model'])

    def test_model_switch_does_not_alter_inflight_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _setup_workspace(root)
            seen = []
            def on_request(body):
                if len(seen) == 1:
                    # Complete the switch while the first request is still in transport.
                    pool.submit(hub.use_model, 'peter', 'builtin:beta').result(timeout=5)
                    self.assertEqual(body['model'], 'alpha-model')
                    self.assertEqual(hub.models_view['use']['peter'], 'builtin:beta')

            with (ThreadPoolExecutor(max_workers=1) as pool,
                  patch('openai.OpenAI', side_effect=_fake_openai(seen, on_request=on_request))):
                _store, _budget, _cfg, clients, chat, hub = _boot(root)
                try:
                    chat.send('in flight')
                    chat.send('next after inflight')
                    self.assertEqual(seen[1]['model'], 'beta-model')
                finally:
                    clients.close()

    def test_live_cap_reload_preserves_history_grants_and_pending_then_enforces_new_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _setup_workspace(root)
            with patch('openai.OpenAI', side_effect=_fake_openai([])):
                _, budget, _, clients, chat, hub = _boot(root, bind_budget=False)
                with clients:
                    chat.send('Record historical spend')
                    day, month, pending = budget.totals()
                    self.assertGreater(day, 0)
                    self.assertEqual(pending, 0)

                    hub.save_models({'limits': {'daily_cny': '25', 'monthly_cny': '500'}})
                    self.assertEqual((budget.daily, budget.monthly), (25, 500))
                    writer = load_character(root, 'probe')
                    writer.models.save({'limits': {'daily_cny': '40', 'monthly_cny': '800'}})
                    hub.refresh_models(reload=True)
                    self.assertEqual((budget.daily, budget.monthly), (40, 800))
                    writer.models.save({'limits': {'daily_cny': '55', 'monthly_cny': '900'}})
                    with self.assertRaises(SettingsError):
                        hub.save_models({'limits': {'daily_cny': '60', 'monthly_cny': '950'}})
                    self.assertEqual((budget.daily, budget.monthly), (55, 900))

                    amount = Decimal('1.25')
                    reservation = budget.reserve_amount('alpha', 'alpha-model', amount, accounting='fixture')
                    with budget.granted(Decimal(3)):
                        self.assertEqual(budget._effective_limits(), (58, 903))
                    self.assertEqual(budget._effective_limits(), (55, 900))
                    hub.save_models({'limits': {'daily_cny': '0.0001', 'monthly_cny': '600'}})
                    with self.assertRaises(BudgetExceeded):
                        budget.reserve_amount('alpha', 'alpha-model', Decimal(1), accounting='fixture')
                    self.assertEqual(budget.totals(), (day, month, amount))
                    budget.settle_estimate(reservation, accounting='fixture', settled_amount=Decimal(0))
                    hub.save_models({'limits': {'daily_cny': '30', 'monthly_cny': '600'}})

                _, budget, _, clients, _, _ = _boot(root)
                with clients:
                    self.assertEqual((budget.daily, budget.monthly), (30, 600))
                    self.assertEqual(budget.totals(), (day, month, 0))

    def test_acceptance_limits_clamp_bound_model_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _setup_workspace(root)
            seen = []
            with patch('openai.OpenAI', side_effect=_fake_openai(seen)):
                _store, budget, _cfg, clients, _chat, hub = _boot(
                    root, acceptance_limits=(Decimal('2'), Decimal('20')),
                )
                try:
                    hub.save_models({'limits': {'daily_cny': '50', 'monthly_cny': '500'}})
                    self.assertEqual(budget.daily, Decimal('2'))
                    self.assertEqual(budget.monthly, Decimal('20'))
                    hub.save_models({'limits': {'daily_cny': '1', 'monthly_cny': '10'}})
                    self.assertEqual(budget.daily, Decimal('1'))
                    self.assertEqual(budget.monthly, Decimal('10'))
                finally:
                    clients.close()

    def test_category_budget_glance_cache_autonomy_toggle_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _setup_workspace(root)
            seen = []
            with patch('openai.OpenAI', side_effect=_fake_openai(seen)):
                _store, budget, cfg, clients, chat, hub = _boot(root)
                try:
                    hub.activity.set_budget_limits({'autonomy': '3.5', 'glance': '1.5', 'daily_max_runs': '7'})
                    self.assertEqual(budget.autonomy_daily, Decimal('3.5'))
                    self.assertEqual(budget.glance_daily, Decimal('1.5'))
                    self.assertEqual(hub.autonomy.daily_budget, Decimal('3.5'))
                    self.assertEqual(hub.autonomy.daily_max_runs, 7)

                    # Populate glance 30s budget cache, then lower glance cap directly without manual invalidation.
                    _, avail_before = hub.glance._budget_available()
                    self.assertTrue(avail_before)
                    hub.activity.set_budget_limits({'glance': '0'})
                    _, avail_after = hub.glance._budget_available()
                    self.assertFalse(avail_after)
                    hub.activity.set_budget_limits({'glance': '1.5'})

                    # Autonomy toggle consistency across hub snapshot, controllers, and chat.
                    hub.set_activity(True)
                    self.assertTrue(hub.snapshot(0)['activity_enabled'])
                    self.assertTrue(hub.autonomy.activity.enabled())
                    self.assertTrue(hub.glance.activity.enabled())
                    self.assertTrue(chat.activity_enabled())

                    hub.set_activity(False)
                    self.assertFalse(hub.snapshot(0)['activity_enabled'])
                    self.assertFalse(hub.autonomy.activity.enabled())
                    self.assertFalse(chat.activity_enabled())

                    hub.set_activity(True)
                finally:
                    clients.close()

                # Restart check.
                _store2, budget2, _cfg2, clients2, _chat2, hub2 = _boot(root)
                try:
                    with self.assertRaises(UserError):
                        hub2.activity.set_budget_limits({'autonomy': '-1'})
                    self.assertEqual(budget2.autonomy_daily, Decimal('3.5'))
                    self.assertEqual(budget2.glance_daily, Decimal('1.5'))
                    self.assertEqual(hub2.autonomy.daily_max_runs, 7)
                    self.assertTrue(hub2.snapshot(0)['activity_enabled'])
                    self.assertTrue(hub2.autonomy.activity.enabled())
                finally:
                    clients2.close()

    def test_consolidation_settings_ui_runtime_budget_recovery_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _setup_workspace(root)
            seen = []
            with patch('openai.OpenAI', side_effect=_fake_openai(seen)):
                store, budget, cfg, clients, chat, hub = _boot(root)
                try:
                    res = set_consolidation_settings(hub, {
                        'enabled': True, 'interval_hours': 12,
                        'max_runs_per_day': 4, 'daily_budget_cny': 2.5, 'timeout_seconds': 40,
                    })
                    self.assertTrue(res['ok'])
                    rev = res['settings_revision']

                    # Stale revision is rejected.
                    conflict = set_consolidation_settings(hub, {'interval_hours': 6}, expected_revision=rev - 1)
                    self.assertFalse(conflict['ok'])
                    self.assertEqual(conflict['status_code'], 409)

                    # UI status, config overview, and runtime settings agree.
                    cs = consolidation_status(hub)
                    self.assertEqual(cs['settings']['enabled'], True)
                    self.assertNotIn('daily_budget_cny', cs['settings'])
                    self.assertNotIn('daily_cap_cny', cs['budget'])
                    ov = config_overview(chat)
                    ov_map = {e['key']: (e['configured']['value'], e['effective']['value']) for e in ov['entries']}
                    self.assertEqual(ov_map['memory.consolidation.enabled'], (True, True))
                    self.assertNotIn('memory.consolidation.daily_budget_cny', ov_map)
                    before = cs['budget']['remaining_cny']
                    other = load_character(root, 'probe')
                    other.models.save({'limits': {'daily_cny': '50', 'monthly_cny': '600'}})
                    hub.refresh_models(reload=True)
                    self.assertNotEqual(consolidation_status(hub)['budget']['remaining_cny'], before)
                finally:
                    clients.close()

                # Restart check.
                _store2, _budget2, _cfg2, clients2, chat2, hub2 = _boot(root)
                try:
                    cs2 = consolidation_status(hub2)
                    self.assertEqual(cs2['settings']['enabled'], True)
                    self.assertEqual(cs2['settings']['interval_hours'], 12)
                    self.assertEqual(cs2['settings'], cs['settings'])
                finally:
                    clients2.close()

    def test_neutral_starter_templates_load_cleanly_with_safe_defaults(self):
        repo = Path(__file__).resolve().parents[1]
        example_persona = (repo / 'persona' / 'peter.example.md').read_text(encoding='utf-8')
        self.assertNotIn('Peter', example_persona)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'characters' / 'nova').mkdir(parents=True)
            (root / 'persona').mkdir()
            (root / 'characters' / 'nova' / 'character.toml').write_text(
                (repo / 'characters' / 'character.example.toml').read_text(encoding='utf-8'), encoding='utf-8')
            (root / 'persona' / 'companion.md').write_text(example_persona, encoding='utf-8')
            cfg = load_character(root, 'nova')
            self.assertEqual((cfg.name, cfg.user_name), ('Companion', 'User'))
            self.assertFalse(cfg.tools.get('host_execution', False))
            self.assertFalse((cfg.tools.get('desktop_file_read') or {}).get('enabled', False))
            for attr in ('web', 'windows_observation', 'windows_interaction', 'screen_pop', 'glance'):
                self.assertFalse((getattr(cfg, attr) or {}).get('enabled', False), attr)


if __name__ == '__main__':
    unittest.main()
