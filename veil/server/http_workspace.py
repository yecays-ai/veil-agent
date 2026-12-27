"""Workspace settings, spending, personal accounts and desktop integrations."""

import logging
import os
import sqlite3
from decimal import Decimal

from veil.brain import brain_p4_api as brain
from veil.brain.consolidation_state import load_persisted as load_cons_persisted
from veil.core.agent_types import UserError, format_cny, identity_text
from veil.core.config_registry import (
    consolidation_config_overview,
    model_config_overview,
    recall_runtime_overview,
)
from veil.core.model_settings import SettingsConflict, SettingsError
from veil.life import bookkeeping, life_records, wallet
from veil.prompts import instructions
from veil.server import settings_notices
from veil.server.http_transport import http_response
from veil.system.ledger_recovery import Store

logger = logging.getLogger('veil.server.http_routes')


def _get_desktop_icons_manager(hub):
    if hasattr(hub, 'desktop_icons_manager') and hub.desktop_icons_manager:
        return hub.desktop_icons_manager
    if hub.chat:
        mgr = getattr(hub.chat.windows_interaction, 'desktop_icons_manager', None)
        if mgr:
            return mgr
    from veil.windows.desktop_icons import (
        DesktopIconsManager,
        FakeDesktopIconsBackend,
        Win32DesktopIconsBackend,
    )
    backend = Win32DesktopIconsBackend() if os.name == 'nt' else FakeDesktopIconsBackend()
    store = getattr(hub, 'store', None) or (getattr(hub.chat, 'store', None) if hub.chat else None)
    if store is None:
        store_root = getattr(hub, 'store_root', 'data')
        store = Store(store_root)
    cfg = hub.chat.cfg
    mgr = DesktopIconsManager(store=store, character_id=cfg.id, backend=backend, cfg=cfg)
    hub.desktop_icons_manager = mgr
    return mgr


class WorkspaceRoutes:
    def _get_config_overview(self, url, query):
        if url.query:
            return http_response(400, {'error': '配置总览不接受查询参数。'})
        cfg = getattr(self.hub.chat, 'cfg', None)
        if not getattr(cfg, 'id', None):
            return http_response(503, {'error': '角色配置尚未就绪。'})
        models = getattr(cfg, 'models', None)
        try:
            settings = models.public() if models is not None else None
        except SettingsError:
            settings = None
        chat_model = None
        if models is not None:
            try:
                selected = models.chosen('peter')
                if (isinstance(selected, tuple) and len(selected) >= 3
                        and selected[2] == cfg.provider):
                    chat_model = selected[0]
            except SettingsError:
                pass
        view = model_config_overview(role_id=cfg.id, settings=settings,
                                     chat_model=chat_model, background_model=self.hub.background_running)
        if getattr(cfg, 'memory', None) is not None:
            recall = recall_runtime_overview(cfg, getattr(self.hub.chat, 'memory', None))
            view['entries'].extend(recall['entries'])
        cons = getattr(self.hub.chat, 'consolidation', None)
        if cons is not None:
            try:
                persisted_cons = load_cons_persisted(getattr(self.hub.chat, 'store', None), cfg.id)
                runtime_cons = cons.settings()
                cons_view = consolidation_config_overview(
                    role_id=cfg.id, persisted=persisted_cons, runtime=runtime_cons,
                )
                view['entries'].extend(cons_view.get('entries') or [])
            except (OSError, UserError, ValueError, sqlite3.Error):
                logger.exception('Cannot read consolidation settings')
        return http_response(200, view)

    def _post_switch(self, path, body):
        enabled = body.get('enabled')
        if not isinstance(enabled, bool):
            return http_response(400, {'error': 'enabled'})
        try:
            if path == '/api/activity':
                if not self.hub.set_activity(enabled):
                    return http_response(409, {'error': 'stopping'})
            elif path == '/api/glance':
                if not self.hub.set_glance(enabled):
                    return http_response(409, {'error': 'unavailable'})
                enabled = self.hub.glance.enabled()
            else:
                if not self.hub.set_quiet_hours(enabled):
                    return http_response(409, {'error': 'unavailable'})
                enabled = self.hub.autonomy.quiet_enabled()
        except UserError as exc:
            return http_response(500, {'error': str(exc)})
        return http_response(200, {'ok': True, 'enabled': enabled})

    def _post_models(self, url, body):
        try:
            with self.hub.cond:
                if self.hub.stopping or self.hub.stopped or self.hub.chat is None or self.hub.chat.cfg.models is None:
                    return http_response(409, {'error': 'unavailable'})
            if url.path == '/api/models/fetch':
                fetched = self.hub.chat.cfg.models.fetch_models(
                    endpoint_id=body.get('endpoint_id'),
                    base_url=body.get('base_url'),
                    key=body.get('key'),
                )
                return http_response(200, {'ok': True, 'models': fetched})
            if url.path == '/api/models':
                view = self.hub.save_models(body)
            else:
                view = self.hub.use_model(body.get('role'), body.get('model'))
        except SettingsConflict as exc:
            return http_response(409, {'ok': False, 'message': str(exc), 'models': self.hub.models_view})
        except SettingsError as exc:
            return http_response(400, {'ok': False, 'message': str(exc)})
        except OSError:
            return http_response(500, {'ok': False, 'message': '模型设置保存结果未确认，请检查磁盘权限，重启后核对再重试。'})
        else:
            return http_response(200, {'ok': True, 'models': view})

    def _get_instructions(self, _query):
        try:
            return http_response(200, instructions.page(self.hub.chat) if self.hub.chat else {'categories': [], 'generated_at': ''})
        except UserError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError as exc:
            return http_response(500, {'error': f'读取指令清单失败：{exc}'})

    def _post_instructions(self, body):
        try:
            return http_response(200, instructions.save_page(self.hub.chat, body))
        except UserError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError as exc:
            return http_response(500, {'error': f'保存指令失败：{exc}'})

    def _post_voice_style(self, body):
        # Ticket 355: Lan switches his "how I talk" reference on or off, or saves an edited text.
        voice_style = getattr(self.hub.chat, 'voice_style', None)
        enabled, text = body.get('enabled'), body.get('text')
        if (enabled is None) == (text is None) or (enabled is not None and not isinstance(enabled, bool)) \
                or (text is not None and not isinstance(text, str)):
            return http_response(400, {'error': 'enabled or text'})
        elif voice_style is None:
            return http_response(409, {'error': 'unavailable'})
        else:
            try:
                if text is not None:
                    voice_style.save(text)
                else:
                    voice_style.set_enabled(enabled)
                return http_response(200, {'ok': True, 'voice_style': voice_style.status(with_text=True)})
            except UserError as exc:
                return http_response(400, {'error': str(exc)})
            except OSError as exc:
                return http_response(500, {'error': str(exc)})

    def _get_budget_summary(self, url):
        if url.query:
            return http_response(400, {'error': '预算总览不接受查询参数。'})
        budget = getattr(self.hub.chat, 'budget', None)
        if budget is None:
            return http_response(503, {'error': '预算账本尚未就绪。'})
        cfg = self.hub.chat.cfg
        try:
            stamp, activity_spend, snapshot = budget.reporting_snapshot(cfg.id)
        except (UserError, OSError, UnicodeError):
            return http_response(503, {'error': '暂时无法核对费用账本。'})
        consolidation_budget = None
        try:
            cs = brain.consolidation_status(self.hub, runs_limit=1)
            if isinstance(cs, dict) and cs.get('available'):
                cs_cfg = cs.get('settings') or {}
                cs_b = cs.get('budget') or {}
                cs_eff = cs.get('effective') or {}
                cs_tot = cs.get('totals') or {}
                budget_unavailable = bool(cs_b.get('unavailable'))
                consolidation_budget = {
                    'enabled': bool(cs_cfg.get('enabled', False)),
                    'daily_cap_cny': format_cny(cs_b.get('daily_cap_cny', cs_cfg.get('daily_budget_cny', '1'))),
                    'spent_cny': None if (v := cs_b.get('spent_cny', '0')) is None else format_cny(v),
                    'pending_cny': None if (v := cs_b.get('pending_cny', '0')) is None else format_cny(v),
                    'remaining_cny': None if (v := cs_b.get('remaining_cny', '0')) is None else format_cny(v),
                    'budget_unavailable': budget_unavailable,
                    'interval_hours': int(cs_cfg.get('interval_hours', 24)),
                    'max_runs_per_day': int(cs_cfg.get('max_runs_per_day', 2)),
                    'timeout_seconds': int(cs_cfg.get('timeout_seconds', 25)),
                    'runs_today': int(cs_eff.get('runs_today', 0)),
                    'status_text': str(cs_eff.get('status_text', '')),
                    'effective_code': str(cs_eff.get('code', '')),
                    'cognition_written': int(cs_tot.get('cognition_written', 0)),
                    'cognition_revised': int(cs_tot.get('cognition_revised', 0)),
                    'settings_revision': int(cs.get('settings_revision', 1)),
                }
        except (OSError, UserError, ValueError, TypeError, sqlite3.Error):
            logger.exception("Cannot read consolidation budget")
            consolidation_budget = None
        experience = getattr(self.hub.chat, 'experience', None)
        experience_budget = experience.status() if experience is not None else None
        autonomy_limits = self.hub.activity.autonomy_settings(cfg)
        wake_active = getattr(getattr(self.hub, 'autonomy', None), 'active', False)
        periods = {period: {f'{key}_cny': format_cny(value) for key, value in totals.items()}
                   for period, totals in snapshot['periods'].items()}
        caps = snapshot['category_caps']
        if consolidation_budget:
            caps['cognitive_consolidation'] = consolidation_budget['daily_cap_cny']
        if experience_budget:
            caps['experience_memory'] = experience_budget['daily_budget_cny']
        for key in caps:
            snapshot['category_spend'].setdefault(key, (0, 0))

        def amounts(spent, reserved):
            return {'spent_cny': format_cny(spent), 'pending_cny': format_cny(reserved)}

        return http_response(200, {
            'schema_version': 1, 'day': stamp[:10], 'month': stamp[:7],
            **periods,
            'pending_cny': format_cny(snapshot['pending']), 'ledger_unverified': snapshot['ledger_unverified'],
            'categories': [{'id': key, **amounts(*paid), 'limit_cny': format_cny(caps[key]) if key in caps else None}
                           for key, paid in snapshot['category_spend'].items()],
            'model_summary': snapshot['model_summary'],
            'breakdown': [{**row, **amounts(row['spent_cny'], row['pending_cny'])} for row in snapshot['breakdown']],
            'autonomy_limits': {
                'daily_max_runs': autonomy_limits['daily_max_runs'],
                'wake_active': wake_active,
                **{k: (format_cny(v.quantize(Decimal('0.000001'))) if isinstance(v, Decimal) else v)
                   for k, v in self.hub.activity.wake_budget(
                       cfg, budget, stamp=stamp, totals=activity_spend).items()},
                'max_tool_steps': cfg.autonomy.get('max_tool_steps', (cfg.tools or {}).get('max_steps', 1)),
                'glance_max_steps': min((cfg.glance or {}).get('max_steps', 4), 4),
            },
            'cognitive_consolidation': consolidation_budget,
            'experience_memory': experience_budget,
        })

    def _post_category_budget(self, body):
        return http_response(*settings_notices.post_category_budget(self.hub, body))

    def _wallet(self, body=None, q=None):
        if self.hub.chat is None:
            return http_response(503, {'error': '服务尚未就绪。'})
        record_id = body.get('id') if isinstance(body, dict) else None
        if q or body is not None and (not isinstance(record_id, str) or not record_id
                                      or record_id.startswith(wallet.TRANSFER_PREFIX)):
            return http_response(400, {'error': 'Invalid wallet request.'})
        try:
            state = wallet.snapshot(self.hub.chat) if body is None else wallet.update(self.hub.chat, body, actor='user', record_id=record_id)
            return http_response(200, state)
        except UserError as exc:
            return http_response(400, {'error': str(exc)})

    def _bookkeeping(self, body=None, q=None):
        if self.hub.chat is None:
            return http_response(503, {'error': 'Service not ready.'})
        if q:
            return http_response(400, {'error': 'Invalid bookkeeping query.'})
        try:
            return http_response(200, bookkeeping.execute(self.hub.chat, body))
        except (UserError, ValueError, KeyError, TypeError) as exc:
            return http_response(400, {'error': str(exc)})

    def _get_life(self, _query):
        if self.hub.chat is None:
            return http_response(503, {'error': '服务尚未就绪，请稍后重试。'})
        try:
            return http_response(200, life_records.desktop_records(self.hub.chat))
        except (OSError, ValueError, UnicodeError, UserError):
            return http_response(500, {'error': '生活记录无法安全读取。'})

    def _post_life(self, body):
        try:
            if self.hub.chat is None:
                return http_response(409, {'error': identity_text('{character_name} 尚未就绪。', getattr(self.hub.chat, 'cfg', None))})
            status, result = life_records.edit_desktop_record(self.hub.chat, body)
            if status == 200 and 'find' not in body:
                self.hub.push('life_updated', '', undone=body.get('undo_auto'))
            return http_response(status, result)
        except (ValueError, TypeError, UnicodeError):
            return http_response(400, {'error': 'invalid life record'})

    def _get_mcp(self, query):
        if self.hub.chat is None or self.hub.stopping or self.hub.stopped:
            return http_response(409, {'error': identity_text('{character_name} 尚未就绪。', getattr(self.hub.chat, 'cfg', None))})
        else:
            self.hub.chat.mcp_services.schemas(retry=query.get('retry') == ['1'])
            return http_response(200, self.hub.chat.mcp_services.view())

    def _post_mcp(self, body):
        from veil.integrations.mcp_services import MCPConfigError, MCPConflict
        if self.hub.chat is None or self.hub.stopping or self.hub.stopped:
            return http_response(409, {'error': identity_text('{character_name} 尚未就绪。', getattr(self.hub.chat, 'cfg', None))})
        else:
            try:
                if not isinstance(body.get('revision'), int) or isinstance(body.get('revision'), bool):
                    return http_response(400, {'error': '缺少 MCP 配置版本，请刷新页面。'})
                services = self.hub.chat.mcp_services
                before = services.view()
                saved = services.save(body, expected_revision=body['revision'])
                settings_notices.mcp_changes(self.hub, before, saved)
                services.schemas()
                return http_response(200, services.view())
            except MCPConflict as exc:
                return http_response(409, {'error': str(exc)})
            except MCPConfigError as exc:
                return http_response(400, {'error': str(exc)})
            except OSError:
                return http_response(500, {'error': 'MCP 配置保存失败。'})

    def _windows_apps_path(self):
        chat = self.hub.chat
        interaction = chat.windows_interaction if chat else None
        return getattr(interaction, 'approved_apps_path', None), interaction

    def _windows_apps_view(self, path, interaction):
        from veil.windows.windows_interaction import list_approved_apps
        approved = list_approved_apps(path, interaction.configured_app_ids if interaction else ()) if path else []
        ids = {row['app_id'] for row in approved}
        builtin, candidates = [], []
        if interaction is not None:
            builtin = [{'app_id': a, 'label': app['label']} for a, app in interaction.applications.items() if a not in ids]
            candidates = interaction.list_candidates()
        return {'apps': approved, 'builtin': builtin, 'candidates': candidates}

    def _get_windows_apps(self, _query):
        path, interaction = self._windows_apps_path()
        try:
            view = self._windows_apps_view(path, interaction)
        except UserError as exc:
            return http_response(500, {'error': str(exc)})
        return http_response(200, view)

    def _post_windows_apps(self, body):
        """Lan adds an open app to Peter's list, or removes one she added (both take effect at once)."""
        path, interaction = self._windows_apps_path()
        body = body if isinstance(body, dict) else {}
        try:
            if path is not None and isinstance(body.get('add'), str):
                if interaction is None or not interaction.approve_open_app(body['add']):
                    return http_response(400, {'error': '没找到这个软件的窗口，请先把它打开再添加。'})
            elif not (path is not None and isinstance(body.get('remove'), str)
                      and interaction.revoke_approved_app(body['remove'])):
                return http_response(400, {'error': 'remove'})
            return http_response(200, self._windows_apps_view(path, interaction))
        except UserError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError as exc:
            return http_response(500, {'error': f'保存失败：{exc}'})

    def _get_desktop_icon_snapshots(self, _query):
        mgr = _get_desktop_icons_manager(self.hub)
        snapshots = mgr.list_snapshots(limit=10)
        return http_response(200, {'snapshots': snapshots})

    def _post_desktop_icons_restore(self, body):
        from veil.windows.desktop_icons import DesktopIconsError
        mgr = _get_desktop_icons_manager(self.hub)
        snap_id = body.get('snapshot_id') if isinstance(body, dict) else None
        try:
            res = mgr.restore_snapshot(snapshot_id=snap_id)
            return http_response(200, {'ok': True, 'result': res})
        except (DesktopIconsError, UserError, ValueError, OSError) as exc:
            return http_response(400, {'error': str(exc)})

    def _post_exit(self, _body):
        state = self.hub.request_stop()
        active = state in {'accepted', 'stopping'}
        return http_response(202 if active else 200, {'ok': True, 'state': state if active else 'stopped'})
