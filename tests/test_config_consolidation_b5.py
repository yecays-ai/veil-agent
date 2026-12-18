"""B5-2 regression tests: config read/write consolidation across UI, runtime, ledger, and restart."""
import json
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from openai import OpenAI

from veil.autonomy.autonomy import AutonomyController, GlanceController
from veil.brain.brain_p4_api import consolidation_status, set_consolidation_settings
from veil.brain.cognitive_consolidation import CognitiveConsolidator, load_persisted
from veil.core.agent_types import BudgetExceeded, format_cny
from veil.core.budget import ActivityState, Budget
from veil.core.character_config import load_character
from veil.core.config_registry import consolidation_config_overview, model_config_overview
from veil.core.model_settings import SettingsError
from veil.core.veil_agent import Chat, Store, make_model
from veil.server.web_agent import Hub


CHAR_TOML = """
id = "probe"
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
enabled = true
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
    chat.consolidation = CognitiveConsolidator(cfg, store, budget, model)
    activity = ActivityState(store.root / cfg.id / 'resident-state.json')
    hub = Hub(cfg.name, activity, media_root=store.root / cfg.id / 'media',
              data_root=store.root, config_root=root)
    hub.acceptance_limits = acceptance_limits
    hub.chat = chat
    hub.activity.bind(chat)
    hub.activity_transition = lambda enabled: chat.set_activity_enabled(hub.activity, enabled)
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
            first, second = [CognitiveConsolidator(cfg, Store(tmp), None, None) for _ in range(2)]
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

    def test_models_ui_chat_autonomy_direct_update_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _setup_workspace(root)
            seen = []
            with patch('openai.OpenAI', side_effect=_fake_openai(seen)):
                _store, budget, cfg, clients, chat, hub = _boot(root)
                try:
                    chat.send('initial')
                    self.assertEqual(seen[-1]['model'], 'alpha-model')

                    # UI switch -> next chat & autonomy follow_chat both use beta-model.
                    hub.use_model('peter', 'builtin:beta')
                    self.assertEqual(hub.models_view['use']['peter'], 'builtin:beta')
                    chat.send('after ui switch')
                    self.assertEqual(seen[-1]['model'], 'beta-model')

                    with budget.autonomous(cfg.id):
                        chat.send('wake follow chat', autonomy=True)
                    self.assertEqual(seen[-1]['model'], 'beta-model')

                    # Autonomy separate model uses alpha-model without altering chat model.
                    hub.use_model('autonomy', 'builtin:alpha')
                    with budget.autonomous(cfg.id):
                        chat.send('wake separate', autonomy=True)
                    self.assertEqual(seen[-1]['model'], 'alpha-model')
                    chat.send('chat still beta')
                    self.assertEqual(seen[-1]['model'], 'beta-model')

                    # Direct ModelSettings mutation without manual hub._sync_chat_model still applies on next send.
                    cfg.models.use('peter', 'builtin:alpha')
                    chat.send('after direct models.use')
                    self.assertEqual(seen[-1]['model'], 'alpha-model')

                    # Switching A -> B -> A before next request clears stale pending_model so next send uses A.
                    hub.use_model('peter', 'builtin:beta')
                    self.assertEqual(chat.cfg.provider['model'], 'beta-model')
                    hub.use_model('peter', 'builtin:alpha')
                    self.assertIsNone(chat.pending_model)
                    chat.send('after revert before send')
                    self.assertEqual(seen[-1]['model'], 'alpha-model')

                    # Stale pending_model does not override a newer ModelSettings revision.
                    chat.switch_model('beta', {**chat.cfg.provider, 'model': 'beta-model'})
                    cfg.models.use('peter', 'builtin:alpha')
                    chat.send('newer models revision beats stale pending')
                    self.assertEqual(seen[-1]['model'], 'alpha-model')

                    # Switch back through UI for restart verification.
                    hub.use_model('peter', 'builtin:beta')
                    ov = model_config_overview(
                        role_id=cfg.id, settings=cfg.models.public(),
                        chat_model=None, background_model=hub.background_running,
                    )
                    peter_entry = next(e for e in ov['entries'] if e['key'] == 'models.peter')
                    self.assertEqual(peter_entry['configured']['value'], 'builtin:beta')
                finally:
                    clients.close()

                # Restart: UI, chat, and autonomy remain consistent with persisted models.json.
                seen.clear()
                _store2, budget2, cfg2, clients2, chat2, hub2 = _boot(root)
                try:
                    self.assertEqual(hub2.models_view['use']['peter'], 'builtin:beta')
                    self.assertEqual(hub2.models_view['use']['autonomy'], 'builtin:alpha')
                    chat2.send('after restart')
                    self.assertEqual(seen[-1]['model'], 'beta-model')
                    with budget2.autonomous(cfg2.id):
                        chat2.send('wake after restart', autonomy=True)
                    self.assertEqual(seen[-1]['model'], 'alpha-model')
                finally:
                    clients2.close()

    def test_model_switch_does_not_alter_inflight_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _setup_workspace(root)
            seen = []
            holder = {}

            def on_request(body):
                if len(seen) == 1:
                    # Mid-flight: queue a model switch; must not mutate the in-flight request or cfg.provider yet.
                    chat = holder['chat']
                    chat.switch_model('beta', {**chat.cfg.provider, 'model': 'beta-model'})
                    self.assertEqual(chat.cfg.provider['model'], 'alpha-model')

            with patch('openai.OpenAI', side_effect=_fake_openai(seen, on_request=on_request)):
                _store, _budget, _cfg, clients, chat, hub = _boot(root)
                holder['chat'] = chat
                try:
                    chat.send('in flight')
                    self.assertEqual(seen[0]['model'], 'alpha-model')
                    # Still alpha until next request starts.
                    self.assertEqual(chat.cfg.provider['model'], 'alpha-model')

                    # Next request uses the queued switched model without needing another hub.use_model call.
                    chat.send('next after inflight')
                    self.assertEqual(seen[1]['model'], 'beta-model')
                finally:
                    clients.close()

    def test_budget_total_reload_conflict_separation_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _setup_workspace(root)
            seen = []
            with patch('openai.OpenAI', side_effect=_fake_openai(seen)):
                # Leave budget unbound in _boot so Hub.refresh_models() is verified to bind it.
                _store, budget, cfg, clients, chat, hub = _boot(root, bind_budget=False)
                self.assertIs(budget.model_settings, cfg.models)
                try:
                    chat.send('record some historical spend')
                    spent_before, month_before, pending_before = budget.totals()
                    self.assertGreater(spent_before, Decimal('0'))
                    self.assertEqual(pending_before, Decimal('0'))

                    # UI save total limits.
                    hub.save_models({'limits': {'daily_cny': '25', 'monthly_cny': '500'}})
                    self.assertEqual(hub.models_view['limits']['daily_cny'], format_cny(Decimal('25')))
                    self.assertEqual(budget.daily, Decimal('25'))
                    self.assertEqual(budget.monthly, Decimal('500'))

                    # Another process modifies models.json limits -> refresh_models(reload=True) syncs budget too.
                    other = load_character(root, 'probe')
                    other.models.save({'limits': {'daily_cny': '40', 'monthly_cny': '800'}})
                    hub.refresh_models(reload=True)
                    self.assertEqual(hub.models_view['limits']['daily_cny'], format_cny(Decimal('40')))
                    self.assertEqual(budget.daily, Decimal('40'))
                    self.assertEqual(budget.monthly, Decimal('800'))

                    # Conflict in save_models triggers reload -> budget matches reloaded values.
                    other.models.save({'limits': {'daily_cny': '55', 'monthly_cny': '900'}})
                    with self.assertRaises(SettingsError):
                        hub.save_models({'limits': {'daily_cny': '60', 'monthly_cny': '950'}})
                    self.assertEqual(hub.models_view['limits']['daily_cny'], format_cny(Decimal('55')))
                    self.assertEqual(budget.daily, Decimal('55'))
                    self.assertEqual(budget.monthly, Decimal('900'))

                    res = budget.reserve_amount('alpha', 'alpha-model', Decimal('1.25'), accounting='test-pending')
                    day_now, month_now, pending_now = budget.totals()
                    self.assertEqual(day_now, spent_before)
                    self.assertEqual(month_now, month_before)
                    self.assertEqual(pending_now, Decimal('1.25'))

                    with budget.granted(Decimal('3')):
                        self.assertEqual(budget.daily_limit(), Decimal('58'))
                        self.assertEqual(budget.monthly_limit(), Decimal('903'))
                    self.assertEqual(budget.daily_limit(), Decimal('55'))
                    self.assertEqual(budget.monthly_limit(), Decimal('900'))
                    hub.save_models({'limits': {'daily_cny': '30', 'monthly_cny': '600'}})
                    self.assertEqual(budget.daily, Decimal('30'))
                    self.assertEqual(budget.daily_limit(), Decimal('30'))
                    self.assertEqual(budget.totals(), (spent_before, month_before, Decimal('1.25')))
                    budget.settle_estimate(res, accounting='test-pending', settled_amount=Decimal('0'))

                    # Ledger enforces updated base limit when lowered below next reserve.
                    hub.save_models({'limits': {'daily_cny': '0.0001', 'monthly_cny': '600'}})
                    with self.assertRaises(BudgetExceeded):
                        budget.reserve_amount('alpha', 'alpha-model', Decimal('1'), accounting='over-cap')
                    hub.save_models({'limits': {'daily_cny': '30', 'monthly_cny': '600'}})
                finally:
                    clients.close()

                _store2, budget2, _cfg2, clients2, _chat2, hub2 = _boot(root)
                try:
                    self.assertEqual(hub2.models_view['limits']['daily_cny'], format_cny(Decimal('30')))
                    self.assertEqual(budget2.daily, Decimal('30'))
                    self.assertEqual(budget2.monthly, Decimal('600'))
                    self.assertEqual(budget2.daily_limit(), Decimal('30'))
                    self.assertEqual(budget2.totals()[0], spent_before)
                finally:
                    clients2.close()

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
                    self.assertIs(chat._activity_owner(), hub.activity)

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
                    self.assertEqual(cs['settings']['daily_budget_cny'], 2.5)
                    self.assertEqual(cs['budget']['daily_cap_cny'], format_cny(Decimal('2.5')))
                    ov = consolidation_config_overview(
                        role_id=cfg.id,
                        persisted=load_persisted(store, cfg.id),
                        runtime=chat.consolidation.settings(),
                    )
                    ov_map = {e['key']: (e['configured']['value'], e['effective']['value']) for e in ov['entries']}
                    self.assertEqual(ov_map['memory.consolidation.enabled'], (True, True))
                    self.assertEqual(ov_map['memory.consolidation.daily_budget_cny'], (2.5, 2.5))

                    # Raising shared total budget via external reload unblocks consolidation recovery check.
                    snap = chat.consolidation._budget_limits_snapshot(chat.consolidation.settings())
                    state = {'budget_exhausted_snapshot': snap}
                    self.assertFalse(chat.consolidation._budget_recovered(state, chat.consolidation.settings(), snap['day']))
                    other = load_character(root, 'probe')
                    other.models.save({'limits': {'daily_cny': '50', 'monthly_cny': '600'}})
                    hub.refresh_models(reload=True)
                    self.assertTrue(chat.consolidation._budget_recovered(state, chat.consolidation.settings(), snap['day']))
                finally:
                    clients.close()

                # Restart check.
                _store2, _budget2, _cfg2, clients2, chat2, hub2 = _boot(root)
                try:
                    cs2 = consolidation_status(hub2)
                    self.assertEqual(cs2['settings']['enabled'], True)
                    self.assertEqual(cs2['settings']['interval_hours'], 12)
                    self.assertEqual(cs2['settings']['max_runs_per_day'], 4)
                    self.assertEqual(cs2['settings']['daily_budget_cny'], 2.5)
                    self.assertEqual(cs2['settings']['timeout_seconds'], 40)
                    self.assertEqual(chat2.consolidation.settings()['daily_budget_cny'], 2.5)
                finally:
                    clients2.close()


if __name__ == '__main__':
    unittest.main()
