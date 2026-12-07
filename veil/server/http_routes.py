"""Routes and domain request handlers for the local VEIL HTTP server."""

import json
import logging
import re
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from veil.autonomy.autonomy import MAX_RUNTIME_SECONDS
from veil.core.agent_types import identity_text, user_name, UserError, format_cny
from veil.server import settings_notices
from veil.core.model_settings import SettingsError
from veil.system import diagnostics

logger = logging.getLogger(__name__)

MAX_BODY = 200_000
MEMORY_CHANGE_PATHS = ('/api/memory/edit', '/api/memory/delete', '/api/memory/versions',
                       '/api/memory/restore-version', '/api/memory/archive',
                       '/api/memory/unarchive',
                       '/api/memory/lock', '/api/memory/seen', '/api/memory/event/split',
                       '/api/memory/event/move')
MEDIA_ID_PATTERN = re.compile(r'^[0-9a-f]{32}$')


class ApiRoutes:
    """Use the server handler transport, authorization and bound application hub."""

    def _get_memory(self, url, query):
        if not self._guard(self.headers.get('X-Token')):
            return
        if url.path == '/api/memory/library':
            from veil.brain.brain_p4_api import library as brain_library
            try:
                self._send(200, brain_library(self.hub, query))
            except sqlite3.Error:
                self._send(503, {'error': 'Brain 数据库暂时无法读取，请稍后重试。'})
            return
        if self.hub.memory_tools is None:
            self._send(404, {'error': 'Memory is not available.'})
            return
        if url.path == '/api/memory/events':
            events = getattr(self.hub.memory_tools, 'events', None)
            items = []
            if events is not None:
                items = [{key: event.get(key) for key in
                          ('event_id', 'title', 'status', 'first_at', 'last_at', 'stage_count', 'confidence',
                           'story_pending', 'dirty', 'pending_review', 'story_source',
                           'first_at_known', 'last_at_known')}
                         for event in events.visible_events()]
            self._send(200, {'items': items, 'count': len(items)})
            return
        if url.path == '/api/memory/event':
            events = getattr(self.hub.memory_tools, 'events', None)
            event_id = query.get('id', [''])[0]
            detail = events.detail(event_id) if events is not None and event_id else None
            if detail:
                mem_id = detail.get('memory_id')
                if mem_id and hasattr(self.hub.memory_tools, 'memory'):
                    title = self.hub.memory_tools.memory.title_for(mem_id) or mem_id
                    detail.setdefault('linked_memories', [{'memory_id': mem_id, 'title': title}])
            self._send(200, detail) if detail else self._send(404, {'error': '没有这段经历。'})
            return
        memory_id = query.get('id', [''])[0]
        try:
            offset = int(query.get('offset', ['0'])[0])
        except (TypeError, ValueError):
            self._send(400, {'error': 'Invalid memory offset.'})
            return
        args = {'memory_id': memory_id, 'offset': offset}
        version = query.get('version', [None])[0]
        if version is not None:
            args['version'] = version
        rendered, state, _ = self.hub.memory_tools.invoke('memory_read', args)
        if state != '成功':
            self._send(404 if state == '被拒绝' else 503, {'error': rendered})
        else:
            try:
                self._send(200, json.loads(rendered))
            except (TypeError, ValueError):
                self._send(503, {'error': 'Ombre memory could not be read right now.'})

    def _get_events(self, query):
        if self._guard(self.headers.get('X-Token')):
            self.hub.last_client_seen = time.time()
            try:
                after = max(0, int((query.get('after') or ['0'])[0]))
            except ValueError:
                after = 0
            if after == 0:
                self.hub.models_reload_pending = True
            if self.hub.models_reload_pending and not self.hub.busy:
                models = getattr(getattr(self.hub.chat, 'cfg', None), 'models', None)
                env_lock = getattr(models, 'env_lock', None)
                lock = getattr(models, 'lock', None)
                if env_lock is None or env_lock.acquire(blocking=False):
                    try:
                        if lock is None or lock.acquire(blocking=False):
                            try:
                                self.hub.refresh_models(reload=True)
                                self.hub.models_reload_pending = False
                            except SettingsError:
                                self.hub.models_reload_pending = False
                            finally:
                                if lock is not None:
                                    lock.release()
                    finally:
                        if env_lock is not None:
                            env_lock.release()
            self._send(200, self.hub.snapshot(after))

    def _get_mcp(self, query):
        if not self._guard(self.headers.get('X-Token')):
            return
        if self.hub.chat is None or self.hub.stopping or self.hub.stopped:
            self._send(409, {'error': identity_text('{character_name} 尚未就绪。', getattr(self.hub.chat, 'cfg', None))})
        else:
            self.hub.chat.mcp_services.schemas(retry=query.get('retry') == ['1'])
            self._send(200, self.hub.chat.mcp_services.view())

    def _get_budget_summary(self, url):
        if not self._guard(self.headers.get('X-Token')):
            return
        if url.query:
            self._send(400, {'error': '预算总览不接受查询参数。'})
            return
        budget = getattr(self.hub.chat, 'budget', None)
        if budget is None:
            self._send(503, {'error': '预算账本尚未就绪。'})
            return
        from veil.system.ledger_recovery import is_unverified
        cfg = getattr(self.hub.chat, 'cfg', None)
        role_id = getattr(cfg, 'id', None)
        settings = getattr(cfg, 'models', None)
        try:
            with budget.mutex:
                stamp = budget.clock()
                day, month, pending = budget.totals(stamp)
                daily_cap, monthly_cap = budget.daily_limit(), budget.monthly_limit()
                categories = []
                caps = {'autonomy': budget.autonomy_daily, 'glance': budget.glance_daily}
                for key in ('autonomy', 'glance', 'delegate',
                            'experience_memory', 'recall_judge', 'calendar_agreements',
                            'cognitive_consolidation'):
                    used, reserved = budget.category_totals(stamp=stamp, category=key)
                    categories.append({'id': key, 'spent_cny': format_cny(used), 'pending_cny': format_cny(reserved),
                                       'limit_cny': format_cny(caps[key]) if key in caps else None})
                models = budget.model_display(stamp)
                breakdown = budget.breakdown(stamp)
                unverified = is_unverified(budget.store.root)
        except (UserError, OSError, UnicodeError):
            self._send(503, {'error': '暂时无法核对费用账本。'})
            return
        consolidation_budget = None
        try:
            from veil.brain.brain_p4_api import consolidation_status
            cs = consolidation_status(self.hub, runs_limit=1)
            if isinstance(cs, dict) and cs.get('available'):
                cs_cfg = cs.get('settings') or {}
                cs_b = cs.get('budget') or {}
                cs_eff = cs.get('effective') or {}
                cs_tot = cs.get('totals') or {}
                consolidation_budget = {
                    'enabled': bool(cs_cfg.get('enabled', False)),
                    'daily_cap_cny': format_cny(cs_b.get('daily_cap_cny', cs_cfg.get('daily_budget_cny', '1'))),
                    'spent_cny': format_cny(cs_b.get('spent_cny', '0')),
                    'pending_cny': format_cny(cs_b.get('pending_cny', '0')),
                    'remaining_cny': format_cny(cs_b.get('remaining_cny', '0')),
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
        except Exception:
            consolidation_budget = None
        experience = getattr(self.hub.chat, 'experience', None)
        experience_budget = experience.status() if experience is not None else None
        autonomy_limits = self.hub.activity.autonomy_settings(cfg)
        wake_active = getattr(getattr(self.hub, 'autonomy', None), 'active', False)
        self._send(200, {
            'schema_version': 1, 'day': stamp[:10], 'month': stamp[:7],
            # limit_cny is the effective cap (base + today's approved raise); the form must
            # edit base_limit_cny, otherwise saving it folds the raise into the base every day.
            'daily': {'spent_cny': format_cny(day), 'limit_cny': format_cny(daily_cap),
                      'base_limit_cny': format_cny(budget.daily), 'raise_cny': format_cny(daily_cap - budget.daily),
                      'remaining_cny': format_cny(daily_cap - day - pending)},
            'monthly': {'spent_cny': format_cny(month), 'limit_cny': format_cny(monthly_cap),
                        'base_limit_cny': format_cny(budget.monthly), 'raise_cny': format_cny(monthly_cap - budget.monthly),
                        'remaining_cny': format_cny(monthly_cap - month - pending)},
            'pending_cny': format_cny(pending), 'ledger_unverified': unverified,
            'categories': categories, 'model_summary': models,
            'autonomy_limits': {
                'daily_max_runs': autonomy_limits['daily_max_runs'],
                'wake_active': wake_active,
                **{k: (format_cny(v.quantize(Decimal('0.000001'))) if isinstance(v, Decimal) else v)
                   for k, v in self.hub.activity.wake_budget(cfg, budget).items()},
                'max_tool_steps': cfg.autonomy.get('max_tool_steps', (cfg.tools or {}).get('max_steps', 1)),
                'max_runtime_minutes': MAX_RUNTIME_SECONDS // 60,
                'glance_max_steps': min((cfg.glance or {}).get('max_steps', 4), 4),
            },
            'breakdown': breakdown,
            'cognitive_consolidation': consolidation_budget,
            'experience_memory': experience_budget,
        })

    def _health_context(self):
        chat = getattr(self.hub, 'chat', None)
        cfg = getattr(chat, 'cfg', None)
        store = getattr(chat, 'store', None)
        if chat is None or cfg is None or store is None:
            return None, None, None, None
        data_root = getattr(self.hub, 'data_root', None) or Path(store.root)
        memory = getattr(chat, 'memory', None)
        auth = getattr(memory, 'brain_authority', None)
        db_path = Path(auth.db_path) if auth is not None and getattr(auth, 'db_path', None) else Path(data_root) / cfg.id / 'brain.db'
        return chat, data_root, cfg.id, db_path

    def _get_brain_health(self, query):
        if not self._guard(self.headers.get('X-Token')):
            return
        chat, data_root, role_id, _db = self._health_context()
        if chat is None:
            self._send(503, {'error': '服务尚未就绪。'})
            return
        from veil.brain.brain_health import load_health_settings, load_latest_report, load_snapshots
        from_date = (query.get('from') or [''])[0]
        to_date = (query.get('to') or [''])[0]
        try:
            settings = load_health_settings(data_root, role_id)
            report = load_latest_report(data_root, role_id, from_date=from_date, to_date=to_date)
            snapshots = load_snapshots(data_root, role_id, limit=30)
        except ValueError:
            self._send(400, {'error': '日期范围格式需为 YYYY-MM-DD。'})
            return
        self._send(200, {
            'schema_version': 1,
            'read_only': True,
            'settings': settings,
            'report': report,
            'snapshots': snapshots,
        })

    def _get_brain_health_export(self, query):
        if not self._guard(self.headers.get('X-Token')):
            return
        chat, data_root, role_id, _db = self._health_context()
        if chat is None:
            self._send(503, {'error': '服务尚未就绪。'})
            return
        from veil.brain.brain_health import export_report, load_latest_report
        report = load_latest_report(data_root, role_id)
        if report is None:
            self._send(404, {'error': '尚未生成健康检查报告，请先执行一次只读检查。'})
            return
        fmt = 'json' if (query.get('format') or ['markdown'])[0] == 'json' else 'markdown'
        self._send(200, {'schema_version': 1, 'format': fmt, 'text': export_report(report, fmt=fmt)})

    def _post_brain_health_scan(self, body):
        chat, data_root, role_id, db_path = self._health_context()
        if chat is None:
            self._send(503, {'error': '服务尚未就绪。'})
            return
        from veil.brain.brain_health import run_health_scan
        from_date = str(body.get('from') or '')
        to_date = str(body.get('to') or '')
        experience = getattr(chat, 'experience', None)
        judge = getattr(getattr(chat, 'memory', None), 'judge', None)
        authority = getattr(getattr(chat, 'memory', None), 'brain_authority', None)
        configured_model = ''
        if authority is not None and hasattr(authority, 'embedding_model'):
            try:
                configured_model = authority.embedding_model() or ''
            except Exception:
                configured_model = ''
        try:
            report = run_health_scan(
                data_root, role_id, db_path,
                from_date=from_date, to_date=to_date,
                experience_status=experience.status() if experience else None,
                judge_status=judge.status() if judge else None,
                configured_embedding_model=configured_model,
            )
        except RuntimeError as exc:
            if str(exc) == 'health_scan_in_progress':
                self._send(409, {'error': '只读健康检查正在进行中，请稍候。'})
                return
            self._send(503, {'error': '健康检查执行失败。'})
            return
        except ValueError:
            self._send(400, {'error': '日期参数无效，应为 YYYY-MM-DD。'})
            return
        except sqlite3.Error:
            self._send(503, {'error': 'Brain 数据库暂时无法读取，健康巡检未完成。'})
            return
        except OSError:
            self._send(500, {'error': '巡检完成但报告未能完整保存，请检查磁盘权限后重试。'})
            return
        self._send(200, {'schema_version': 1, 'read_only': True, 'report': report})

    def _post_brain_health_settings(self, body):
        chat, data_root, role_id, _db = self._health_context()
        if chat is None:
            self._send(503, {'error': '服务尚未就绪。'})
            return
        from veil.brain.brain_health import save_health_settings
        try:
            updated = save_health_settings(data_root, role_id, body)
        except ValueError as exc:
            self._send(400, {'error': str(exc)})
            return
        except OSError:
            self._send(500, {'error': '巡检设置未能保存，请检查磁盘权限后重试。'})
            return
        self._send(200, {'schema_version': 1, 'settings': updated})

    def _get_brain(self, url, query):
        path = url.path
        if path == '/api/brain/overview':
            if not self._guard(self.headers.get('X-Token')):
                return
            if url.query:
                self._send(400, {'error': 'Brain 总览不接受查询参数。'})
                return
            from veil.brain.brain_p4_api import overview as brain_overview
            try:
                self._send(200, brain_overview(self.hub))
            except sqlite3.Error:
                self._send(503, {'error': 'Brain 数据库暂时无法读取，请稍后重试。'})
        elif path == '/api/brain/growth':
            if not self._guard(self.headers.get('X-Token')):
                return
            from veil.brain.brain_p4_api import growth_analysis
            try:
                self._send(200, growth_analysis(
                    self.hub,
                    range_key=(query.get('range') or ['7d'])[0],
                    from_date=(query.get('from_date') or [''])[0],
                    to_date=(query.get('to_date') or [''])[0],
                ))
            except ValueError as exc:
                self._send(400, {'error': str(exc)})
            except sqlite3.Error:
                self._send(503, {'error': 'Brain 数据库暂时无法读取，请稍后重试。'})
        elif path == '/api/brain/day-changes':
            if not self._guard(self.headers.get('X-Token')):
                return
            from veil.brain.brain_p4_api import day_changes
            try:
                self._send(200, day_changes(self.hub, (query.get('date') or [''])[0]))
            except sqlite3.Error:
                self._send(503, {'error': 'Brain 数据库暂时无法读取，请稍后重试。'})
        elif path == '/api/brain/growth-report':
            if not self._guard(self.headers.get('X-Token')):
                return
            from veil.brain.brain_p4_api import generate_growth_report
            try:
                inc_content = (query.get('include_content') or ['1'])[0] not in ('0', 'false', 'False')
                inc_health = (query.get('include_health') or ['0'])[0] in ('1', 'true', 'True')
                self._send(200, generate_growth_report(
                    self.hub,
                    from_date=(query.get('from_date') or [''])[0],
                    to_date=(query.get('to_date') or [''])[0],
                    include_content=inc_content,
                    include_health=inc_health,
                    fmt=(query.get('format') or ['full'])[0],
                ))
            except ValueError as exc:
                self._send(400, {'error': str(exc)})
            except sqlite3.Error:
                self._send(503, {'error': 'Brain 数据库暂时无法读取，请稍后重试。'})
        elif path == '/api/brain/recall-turns':
            if not self._guard(self.headers.get('X-Token')):
                return
            from veil.brain.recall.recall_reports import recall_turns
            try:
                page_num = int((query.get('page') or ['1'])[0] or 1)
                limit_num = int((query.get('limit') or ['20'])[0] or 20)
            except ValueError:
                self._send(400, {'error': '分页参数 page 与 limit 必须为整数。'})
                return
            self._send(200, recall_turns(
                self.hub,
                page=page_num,
                limit=limit_num,
                date=(query.get('date') or [''])[0],
                purpose=(query.get('purpose') or [''])[0],
                model=(query.get('model') or [''])[0],
                status=(query.get('status') or [''])[0],
            ))
        elif path == '/api/brain/recall-report':
            if not self._guard(self.headers.get('X-Token')):
                return
            from veil.brain.recall.recall_reports import recall_turn_report
            self._send(200, recall_turn_report(self.hub, (query.get('request_id') or [''])[0]))
        elif path == '/api/brain/memory-weights':
            if not self._guard(self.headers.get('X-Token')):
                return
            from veil.brain.brain_p4_api import memory_weights_status
            self._send(200, memory_weights_status(self.hub))
        elif path == '/api/brain/consolidation':
            if not self._guard(self.headers.get('X-Token')):
                return
            from veil.brain.brain_p4_api import consolidation_status
            try:
                runs_limit = max(1, min(50, int((query.get('limit') or ['12'])[0] or 12)))
                experience_page = max(1, int((query.get('experience_page') or ['1'])[0] or 1))
                experience_limit = max(1, min(500, int((query.get('experience_limit') or ['100'])[0] or 100)))
            except ValueError:
                self._send(400, {'error': 'limit / experience_page / experience_limit 必须为整数。'})
                return
            self._send(200, consolidation_status(
                self.hub, runs_limit=runs_limit,
                experience_page=experience_page, experience_limit=experience_limit,
            ))
        elif path == '/api/brain/experience-detail':
            if not self._guard(self.headers.get('X-Token')):
                return
            from veil.brain import p7_console
            exp_id = str((query.get('id') or [''])[0] or '')
            if not exp_id:
                self._send(400, {'ok': False, 'error': '缺少经验 ID。'})
                return
            res = p7_console.experience_detail(self.hub, exp_id)
            self._send(200 if res.get('ok') else 404, res)
        elif path == '/api/brain/experience-feedback':
            if not self._guard(self.headers.get('X-Token')):
                return
            from veil.brain import p7_console
            try:
                limit_num = max(1, min(1000, int((query.get('limit') or ['300'])[0] or 300)))
            except ValueError:
                self._send(400, {'ok': False, 'error': 'limit 必须为整数。'})
                return
            self._send(200, p7_console.feedback_view(
                self.hub, exp_id=str((query.get('exp_id') or [''])[0] or ''), limit=limit_num,
            ))
        elif path == '/api/brain/p7-recall':
            if not self._guard(self.headers.get('X-Token')):
                return
            from veil.brain import p7_console
            try:
                limit_num = max(1, min(200, int((query.get('limit') or ['30'])[0] or 30)))
            except ValueError:
                self._send(400, {'ok': False, 'error': 'limit 必须为整数。'})
                return
            self._send(200, p7_console.recall_diagnostics(self.hub, limit=limit_num))
        elif path == '/api/brain/memory-proposals':
            if not self._guard(self.headers.get('X-Token')):
                return
            from veil.brain.brain_p4_api import memory_proposals
            try:
                limit_num = max(1, min(200, int((query.get('limit') or ['50'])[0] or 50)))
            except ValueError:
                self._send(400, {'error': 'limit 必须为整数。'})
                return
            self._send(200, memory_proposals(
                self.hub,
                memory_id=(query.get('memory_id') or [''])[0],
                status=(query.get('status') or [''])[0],
                limit=limit_num,
            ))
        elif path == '/api/brain/health':
            self._get_brain_health(query)
        elif path == '/api/brain/health/export':
            self._get_brain_health_export(query)
        else:
            self._send(404, {'error': 'not found'})

    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if url.path == '/api/health':
            if self._guard(self.headers.get('X-Token')):
                self._send(200, {'name': self.hub.name, 'character_name': self.hub.name,
                                 'user_name': user_name(getattr(self.hub.chat, 'cfg', None)), 'ready': self.hub.ready, 'stopped': self.hub.stopped})
        elif url.path.startswith('/game/'):
            self._get_game(url)
        elif url.path.startswith('/api/brain/'):
            self._get_brain(url, query)
        elif url.path == '/api/peter-page/versions':
            if not self._guard(self.headers.get('X-Token')):
                return
            from veil.brain.brain_p4_api import learned_versions
            self._send(200, {'items': learned_versions(self.hub)})
        elif url.path in ('/api/memory/library', '/api/memory/read',
                          '/api/memory/events', '/api/memory/event'):
            self._get_memory(url, query)
        elif url.path in ('/api/attachment', '/api/attachment-text'):
            self._get_attachment(url, query)
        elif url.path.startswith('/sticker/'):
            self._get_sticker_file(url, query)
        elif url.path == '/api/config/overview':
            if not self._guard(self.headers.get('X-Token')):
                return
            if url.query:
                self._send(400, {'error': '配置总览不接受查询参数。'})
                return
            cfg = getattr(self.hub.chat, 'cfg', None)
            if not getattr(cfg, 'id', None):
                self._send(503, {'error': '角色配置尚未就绪。'})
                return
            from veil.core.config_registry import (
                consolidation_config_overview,
                model_config_overview,
            )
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
                            and selected[2] == cfg.provider
                            and not getattr(self.hub.chat, 'pending_model', None)):
                        chat_model = selected[0]
                except SettingsError:
                    pass
            view = model_config_overview(role_id=cfg.id, settings=settings,
                                         chat_model=chat_model, background_model=self.hub.background_running)
            cons = getattr(self.hub.chat, 'consolidation', None)
            if cons is not None:
                try:
                    from veil.brain.cognitive_consolidation import load_persisted as load_cons_persisted
                    persisted_cons = load_cons_persisted(getattr(self.hub.chat, 'store', None), cfg.id)
                    runtime_cons = cons.settings()
                    cons_view = consolidation_config_overview(
                        role_id=cfg.id, persisted=persisted_cons, runtime=runtime_cons,
                    )
                    view['entries'].extend(cons_view.get('entries') or [])
                except Exception:
                    pass
            self._send(200, view)
        elif url.path == '/api/config/inventory':
            if not self._guard(self.headers.get('X-Token')):
                return
            if url.query:
                self._send(400, {'error': '审计清单不接受查询参数。'})
                return
            import csv
            columns = ('id', 'domain', 'module', 'item', 'key', 'source', 'storage',
                       'default', 'effective', 'range', 'modify', 'precedence', 'timing',
                       'persistence', 'risk', 'category', 'page', 'effective_class', 'effective_check')
            try:
                report = self.project_root / 'docs' / 'reports' / 'config-audit' / 'config-inventory.csv'
                with report.open(encoding='utf-8-sig', newline='') as handle:
                    reader = csv.DictReader(handle, strict=True)
                    if reader.fieldnames != list(columns):
                        raise ValueError('invalid audit header')
                    rows = list(reader)
                if not rows or any(None in row or any(row[key] is None for key in columns) for row in rows):
                    raise ValueError('invalid audit rows')
            except (OSError, UnicodeError, csv.Error, ValueError):
                self._send(503, {'error': '当前后端缺少可用的 #446 审计清单。'})
                return
            self._send(200, {'schema_version': 1, 'audit': '#446', 'rows': rows})
        elif url.path == '/api/budget/summary':
            self._get_budget_summary(url)
        elif url.path == '/api/pending-approvals':
            if not self._guard(self.headers.get('X-Token')):
                return
            try:
                self._send(200, self.hub.pending_approvals())
            except UserError as exc:
                self._send(400, {'error': str(exc)})
        elif url.path.startswith('/media/'):
            self._get_media(url, query)
        elif url.path == '/api/diagnostics/memory-review':
            if self._guard(self.headers.get('X-Token')):
                from veil.server.settings_notices import memory_review_action
                memory_review_action(self)
        elif route := self._GET_ROUTES.get(url.path):
            handler, takes_query = route
            if takes_query:
                getattr(self, handler)(query)
            else:
                getattr(self, handler)()
        else:
            self._send(404, {'error': 'not found'})

    def _post_memory_change(self, url):
        try:
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= 64 * 1024:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict) or not isinstance(body.get('id'), str):
                raise ValueError
        except (ValueError, TypeError, UnicodeError):
            self._send(400, {'error': '无效请求。'})
            return
        if self.hub.memory_tools is None:
            self._send(404, {'error': 'Ombre 记忆暂不可用。'})
            return
        try:
            tools = self.hub.memory_tools
            extra = {}
            if url.path == '/api/memory/edit':
                # Ticket 456 review: an edit without a concurrency token could silently
                # overwrite a background update, so the token is now mandatory.
                expected_sha = body.get('expected_sha256')
                if not isinstance(expected_sha, str) or not expected_sha:
                    self._send(400, {'error': '缺少内容校验值，请刷新记忆页后重试。'})
                    return
                from veil.brain.brain_p4_api import memory_sha256
                current_sha = memory_sha256(self.hub, body['id'], full=expected_sha.startswith('v2:'))
                if not current_sha:
                    self._send(409, {
                        'error': '这条记忆当前读不到（可能已被删除），这次没有保存。',
                        'conflict': True,
                    })
                    return
                if current_sha != expected_sha:
                    self._send(409, {
                        'error': '这段记忆在你编辑期间已被更新，请刷新核对后再保存（你的草稿仍保留）。',
                        'conflict': True,
                        'server_sha256': current_sha,
                    })
                    return
                ok, message = tools.panel_edit(body['id'], body.get('changes') or {}
                                               if isinstance(body.get('changes'), dict) else {},
                                               expected_sha256=expected_sha)
            elif url.path == '/api/memory/delete':
                ok, message = tools.panel_delete(body['id'])
            elif url.path == '/api/memory/versions':
                versions = tools.panel_versions(body['id'])
                if versions is not None:
                    from veil.brain.brain_p4_api import compute_line_diff, memory_sha256
                    cur_body = tools.memory.content_for(body['id']) or '' if hasattr(tools, 'memory') else ''
                    for v in versions:
                        v['diff'] = compute_line_diff(v.get('body', ''), cur_body)
                    extra = {'versions': versions, 'current_sha256': memory_sha256(self.hub, body['id'])}
                else:
                    extra = {'versions': []}
                ok, message = versions is not None, '这条记忆不存在或已经删除。'
            elif url.path == '/api/memory/restore-version':
                index = body.get('index')
                expected_sha = body.get('expected_sha256', '')
                ok, message = (tools.panel_restore_version(body['id'], index, expected_sha256=expected_sha)
                               if type(index) is int and isinstance(expected_sha, str)
                               else (False, '无效请求。'))
            elif url.path == '/api/memory/archive':
                ok, message = tools.panel_archive(body['id'])
            elif url.path == '/api/memory/unarchive':
                ok, message = tools.panel_unarchive(body['id'])
            elif url.path == '/api/memory/lock':
                ok, message = tools.panel_lock(body['id'], body.get('locked') is True)
            elif url.path == '/api/memory/event/split':
                events = getattr(tools, 'events', None)
                stage_ids = body.get('stage_ids')
                new_id = (events.split_event(body['id'], stage_ids, body.get('title') or '')
                          if events is not None and isinstance(stage_ids, list) else None)
                ok, message, extra = bool(new_id), ('没有可拆出的阶段。' if not new_id else ''), (
                    {'event_id': new_id} if new_id else {})
            elif url.path == '/api/memory/event/move':
                events = getattr(tools, 'events', None)
                moved = (events.move_stage(body['id'], body.get('to'))
                         if events is not None and isinstance(body.get('to'), str) else False)
                ok, message = bool(moved), (identity_text('这段经历被 {user_name} 改过或锁定，不能移动。', getattr(self.hub.chat, 'cfg', None)) if not moved else '')
            else:
                ok, message = tools.panel_seen(body['id'])
        except Exception:
            logger.exception('Memory change failed: %s', url.path)
            ok, message, extra = False, '记忆操作未完成，请刷新核对后重试。', {}
        self._send(200 if ok else 409, {'ok': True, 'message': message, **extra} if ok else {'error': message})
        return

    def _post_message_action(self, body):
        action, message_id = body.get('action'), body.get('message_id')
        if action == 'memory':
            try:
                items = self.hub.message_memory(message_id)
            except UserError as exc:
                self._send(409, {'ok': False, 'message': str(exc)})
            else:
                self._send(200, {'ok': True, 'items': items,
                                 'kinds': self.hub.message_memory_kinds(message_id, items)})
            return
        result = self.hub.message_action(action, message_id, message_ids=body.get('message_ids'),
                                    content=body.get('content'), favorite=body.get('favorite'),
                                    card=body.get('card'))
        accepted = result in ('已开始重新生成。', '消息已删除。', '已删除所选消息。', '消息已撤回。',
                              '消息已更新。', '已收藏消息。', '已取消收藏。', '虚拟卡片已发送。',
                              '虚拟卡片状态已更新。')
        self._send(200 if accepted else 409,
                   {'ok': accepted, 'message': result, 'action': action if accepted else None})
        return

    def _post_send(self, body):
        text = body.get('text')
        request_id = body.get('request_id')
        if not isinstance(text, str) or not text.strip():
            self._send(400, {'error': 'empty'})
        elif not isinstance(request_id, str) or not request_id or len(request_id) > 100:
            self._send(400, {'error': 'request_id'})
        else:
            text = text.strip()
            supplied_media = body.get('media') if 'media' in body else None
            if (supplied_media is not None and
                    (not isinstance(supplied_media, dict) or supplied_media.get('id') is None)):
                result = 'media'
            else:
                media_id = supplied_media.get('id') if supplied_media is not None else None
                result = self.hub.submit(text, request_id, media_id)
            if result in ('accepted', 'duplicate'):
                if result == 'accepted' and text == '/quit':
                    self.hub.push('notice', '正在保存并退出，稍等几秒，然后可以关掉这个页面。')
                self._send(200, {'ok': True, 'duplicate': result == 'duplicate'})
            elif result == 'media':
                self._send(400, {'error': 'invalid media'})
            elif result == 'media_command':
                self._send(400, {'error': 'media cannot be sent with a command'})
            elif result == 'storage':
                self._send(500, {'error': 'storage', 'message': self.hub.submit_errors.pop(request_id, '')})
            elif result == 'media_storage':
                response = {'error': 'media_storage', 'message': self.hub.submit_errors.pop(request_id, '')}
                if (isinstance(supplied_media, dict) and isinstance(media_id, str)
                        and self.hub.media_info(media_id)
                        and self.hub.media_info(media_id).get('kind') == 'voice'):
                    response['media'] = self.hub.media_info(media_id)
                self._send(500, response)
            else:
                response = {'error': result}
                if (isinstance(supplied_media, dict) and isinstance(media_id, str)
                        and self.hub.media_info(media_id)
                        and self.hub.media_info(media_id).get('kind') == 'voice'):
                    self.hub.mark_voice_unsent(
                        self.hub.media_info(media_id),
                        identity_text('{character_name} 正在回复或暂时不可用；录音和识别文字已保留，可以重试发送。', getattr(self.hub.chat, 'cfg', None)))
                    response['media'] = self.hub.media_info(media_id)
                self._send(409, response)

    def _post_voice_retry(self, body):
        media_id = body.get('media_id')
        if not isinstance(media_id, str) or not MEDIA_ID_PATTERN.fullmatch(media_id):
            self._send(400, {'error': 'invalid voice'})
        else:
            transcript, error = self.hub.retry_voice_transcription(media_id)
            media = self.hub.media_info(media_id)
            if not media:
                self._send(404, {'error': 'invalid voice'})
            else:
                self._send(200, {'ok': True, 'media': media, 'transcript': transcript,
                                 'transcription_error': error})

    def _post_approve(self, body):
        answer = body.get('answer')
        if answer not in ('y', 'n'):
            self._send(400, {'error': 'answer'})
        elif not self.hub.answer(body.get('id'), answer):
            self._send(409, {'error': 'no such pending approval'})
        else:
            self._send(200, {'ok': True})

    def _post_stop(self):
        if self.hub.stop_turn():
            self._send(200, {'ok': True})
        else:
            self._send(409, {'error': 'not replying'})

    def _post_typing(self, body):
        if not isinstance(body.get('typing'), bool):
            self._send(400, {'error': 'typing'})
        elif self.hub.set_typing(body['typing']):
            self._send(200, {'ok': True})
        else:
            self._send(409, {'error': 'stopping'})

    def _post_composing(self, body):
        if not isinstance(body.get('composing'), bool):
            self._send(400, {'error': 'composing'})
            return
        raw_client_id = body.get('client_id')
        client_id = raw_client_id.strip()[:128] if isinstance(raw_client_id, str) and raw_client_id.strip() else None
        raw_seq = body.get('seq')
        seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
        if self.hub.set_composing(body['composing'], client_id=client_id, seq=seq):
            self._send(200, {'ok': True})
        else:
            self._send(409, {'error': 'stopping'})

    def _post_request_reply(self):
        if self.hub.request_reply():
            self._send(202, {'ok': True})
        else:
            self._send(409, {'error': 'stopping'})

    def _post_category_budget(self, body):
        return settings_notices.post_category_budget(self, body)

    def _post_mcp(self, body):
        from veil.integrations.mcp_services import MCPConfigError, MCPConflict
        if self.hub.chat is None or self.hub.stopping or self.hub.stopped:
            self._send(409, {'error': identity_text('{character_name} 尚未就绪。', getattr(self.hub.chat, 'cfg', None))})
        else:
            try:
                if not isinstance(body.get('revision'), int) or isinstance(body.get('revision'), bool):
                    self._send(400, {'error': '缺少 MCP 配置版本，请刷新页面。'})
                    return
                services = self.hub.chat.mcp_services
                before = services.view()
                saved = services.save(body, expected_revision=body['revision'])
                settings_notices.mcp_changes(self.hub, before, saved)
                services.schemas()
                self._send(200, services.view())
            except MCPConflict as exc:
                self._send(409, {'error': str(exc)})
            except MCPConfigError as exc:
                self._send(400, {'error': str(exc)})
            except OSError:
                self._send(500, {'error': 'MCP 配置保存失败。'})

    def _get_request_snapshots(self, query):
        if not self._guard(self.headers.get('X-Token')):
            return
        from veil.system import request_snapshots
        chat = self.hub.chat
        if chat is None:
            self._send(503, {'error': '服务还没准备好。'})
            return
        raw = (query.get('limit') or ['12'])[0]
        limit = max(1, min(40, int(raw))) if str(raw).isdigit() else 12
        self._send(200, {'items': request_snapshots.recent(chat.store.root, chat.cfg.id, limit, include_unsent=True)})

    def _get_request_snapshot(self, query):
        if not self._guard(self.headers.get('X-Token')):
            return
        from veil.system import request_snapshots
        chat = self.hub.chat
        if chat is None:
            self._send(503, {'error': '服务还没准备好。'})
            return
        request_id = (query.get('id') or [''])[0]
        message_id = (query.get('message_id') or [''])[0]
        if message_id and not request_id:
            request_id = ''
            try:
                rows = chat.store.read_tail(chat.path, 400)
            except (OSError, UserError):
                rows = chat.store.read(chat.path)
            for row in reversed(rows):
                if (isinstance(row, dict) and row.get('message_id') == message_id
                        and isinstance(row.get('request_id'), str) and row['request_id']):
                    request_id = row['request_id']
                    break
            if not request_id:
                self._send(404, {'error': '这条消息没有关联的请求快照。'})
                return
        elif not request_id:
            self._send(400, {'error': '缺少 id 或 message_id。'})
            return
        from veil.system import diagnostics
        failure = next((row for row in reversed(diagnostics._rows(
            diagnostics.provider_path(chat.store.root, chat.cfg.id), 400))
            if row.get('request_id') == request_id), None)
        failure = (diagnostics.redact_text(str(failure.get('type') or '') + ' · ' +
                   str(failure.get('status') or '') + ' · ' + str(failure.get('detail') or ''))
                   if failure else '')
        bundle = request_snapshots.for_request(chat.store.root, chat.cfg.id, request_id, include_unsent=True)
        if not bundle:
            self._send(404, {'error': '没有这一轮的快照：可能未生成、已清理或记录失败；无法还原当时的请求。'
                                    + (' 模型失败记录：' + failure if failure else '')})
            return
        bundle['failure'] = failure
        previous = request_snapshots.previous_request(chat.store.root, chat.cfg.id, bundle['steps'][0])
        for record in bundle['steps']:
            record['comparison'] = request_snapshots.comparison(record, previous)
        self._send(200, bundle)

    def _diagnostic_context(self):
        chat = self.hub.chat
        if chat is None:
            return None, None, None
        try:
            stat = (chat.store.root / f'{chat.cfg.id}/tools.jsonl').stat()
            key = (chat.cfg.id, stat.st_size, stat.st_mtime_ns, 240)
        except OSError:
            key = None
        return chat, chat.cfg.id, self.hub.tool_inventory(key)

    @staticmethod
    def _hours(query):
        raw = (query.get('hours') or [''])[0]
        return max(1, min(24 * 30, int(raw))) if str(raw).isdigit() else 72

    def _get_diagnostics_overview(self):
        if not self._guard(self.headers.get('X-Token')):
            return
        chat, role, inventory = self._diagnostic_context()
        if chat is None:
            self._send(503, {'error': '服务还没准备好。'})
            return
        try:
            data = diagnostics.overview(self.hub.data_root, role, hub=self.hub, inventory=inventory)
            if getattr(chat, 'user_notices', None):
                from veil.chat.chat_search import unresolved_autonomous_actions
                data['maintenance'] = chat.user_notices.maintenance_items()
                data['unverified_actions'] = list(unresolved_autonomous_actions(
                    chat.store, role, getattr(chat, 'autonomy_run_id', None)))[-20:]
            diagnostics.snapshot_if_stale(self.hub.data_root, role, data)
        except Exception:
            logger.exception('diagnostics overview failed')
            self._send(503, {'error': '诊断数据暂时读不到。'})
            return
        self._send(200, data)

    def _get_diagnostics_issues(self, query):
        if not self._guard(self.headers.get('X-Token')):
            return
        chat, role, _inventory = self._diagnostic_context()
        if chat is None:
            self._send(503, {'error': '服务还没准备好。'})
            return
        module = (query.get('module') or [''])[0]
        limit = (query.get('limit') or ['120'])[0]
        limit = max(1, min(200, int(limit))) if str(limit).isdigit() else 120
        mcp_services = getattr(chat, 'mcp_services', None)
        mcp_errors = dict(getattr(mcp_services, 'errors', {}) or {}) if mcp_services is not None else {}
        mcp_error_times = dict(getattr(mcp_services, 'error_times', {}) or {}) if mcp_services is not None else {}
        try:
            rows = diagnostics.recent_issues(
                self.hub.data_root, role, hours=self._hours(query),
                mcp_errors=mcp_errors, mcp_error_times=mcp_error_times)
        except Exception:
            logger.exception('diagnostics issues failed')
            self._send(503, {'error': '诊断数据暂时读不到。'})
            return
        if module:
            rows = [row for row in rows if row.get('module') == module]
        self._send(200, {'items': rows[:limit], 'total': len(rows)})

    def _get_diagnostics_trace(self, query):
        if not self._guard(self.headers.get('X-Token')):
            return
        chat, role, _inventory = self._diagnostic_context()
        if chat is None:
            self._send(503, {'error': '服务还没准备好。'})
            return
        values = {}
        for name in ('request_id', 'run_id', 'call_id'):
            value = (query.get(name) or [''])[0]
            if value and not diagnostics.valid_id(value):
                self._send(400, {'error': '参数不对。'})
                return
            values[name] = value
        if not any(values.values()):
            self._send(400, {'error': '需要 request_id、run_id 或 call_id 之一。'})
            return
        try:
            chain = diagnostics.trace(self.hub.data_root, role, **values)
            # A wake id resolves to its own request ids; the snapshot list must
            # come from the resolved turn, not from the (empty) parameter.
            steps = diagnostics.snapshots(self.hub.data_root, role,
                                          (chain or {}).get('request_id') or '')
        except Exception:
            logger.exception('diagnostics trace failed')
            self._send(503, {'error': '这一轮的诊断暂时读不到。'})
            return
        self._send(200, {'chain': chain, 'snapshots': steps})

    def _get_diagnostics_report(self, query):
        if not self._guard(self.headers.get('X-Token')):
            return
        chat, role, inventory = self._diagnostic_context()
        if chat is None:
            self._send(503, {'error': '服务还没准备好。'})
            return
        scope = (query.get('scope') or ['overview'])[0]
        issue_id = (query.get('id') or [''])[0]
        if issue_id and not diagnostics.valid_id(issue_id):
            self._send(400, {'error': '参数不对。'})
            return
        try:
            text = diagnostics.report_text(self.hub.data_root, role, hub=self.hub, inventory=inventory,
                                           hours=self._hours(query),
                                           issue_id=issue_id if scope == 'issue' else '')
        except Exception:
            logger.exception('diagnostics report failed')
            self._send(503, {'error': '报告暂时生成不了。'})
            return
        if scope == 'issue' and not text:
            self._send(404, {'error': '找不到这条异常记录（可能已超出当前时间窗）。'})
            return
        self._send(200, {'text': text, 'characters': len(text)})

    def _get_diagnostics_links(self):
        if not self._guard(self.headers.get('X-Token')):
            return
        chat, role, _inventory = self._diagnostic_context()
        if chat is None:
            self._send(503, {'error': '服务还没准备好。'})
            return
        self._send(200, {'items': diagnostics.links(self.hub.data_root, role, chat.cfg)})

    def _post_brain(self, url, body):
        path = url.path
        if path == '/api/brain/health/scan':
            self._post_brain_health_scan(body)
        elif path == '/api/brain/health/settings':
            self._post_brain_health_settings(body)
        elif path == '/api/brain/layer-toggle':
            from veil.brain.brain_p4_api import toggle_layer
            res = toggle_layer(self.hub, str(body.get('layer_id') or ''), bool(body.get('enabled')))
            code = 200 if res.get('ok') else int(res.get('status_code') or 400)
            self._send(code, res)
        elif path == '/api/brain/memory-weights':
            from veil.brain.brain_p4_api import set_memory_weights
            values = body.get('values') if isinstance(body.get('values'), dict) else body
            res = set_memory_weights(self.hub, values)
            code = 200 if res.get('ok') else int(res.get('status_code') or 400)
            self._send(code, res)
        elif path == '/api/brain/memory-proposal':
            from veil.brain.brain_p4_api import decide_memory_proposal
            res = decide_memory_proposal(
                self.hub, str(body.get('proposal_id') or ''),
                str(body.get('action') or ''), note=str(body.get('note') or ''))
            code = 200 if res.get('ok') else int(res.get('status_code') or 400)
            self._send(code, res)
        elif path == '/api/brain/memory-reevaluate':
            from veil.brain.brain_p4_api import reevaluate_memory
            memory_id = str(body.get('id') or body.get('memory_id') or '')
            if not memory_id:
                self._send(400, {'error': '缺少记忆 ID。'})
                return
            res = reevaluate_memory(self.hub, memory_id)
            code = 200 if res.get('ok') else int(res.get('status_code') or 400)
            self._send(code, res)
        elif path == '/api/brain/consolidation/settings':
            from veil.brain.brain_p4_api import set_consolidation_settings
            values = body.get('values') if isinstance(body.get('values'), dict) else body
            exp_rev = body.get('expected_revision')
            if exp_rev is not None and (type(exp_rev) is bool or not isinstance(exp_rev, int) or exp_rev < 1):
                self._send(400, {'ok': False, 'error': 'expected_revision 必须是正整数。'})
                return
            if values is body and 'expected_revision' in body:
                values = {k: v for k, v in body.items() if k != 'expected_revision'}
            res = set_consolidation_settings(self.hub, values, expected_revision=exp_rev)
            code = 200 if res.get('ok') else int(res.get('status_code') or 400)
            self._send(code, res)
        elif path == '/api/brain/consolidation/run':
            raw_force = body.get('force', False)
            if type(raw_force) is not bool:
                self._send(400, {'ok': False, 'error': 'force 必须是布尔值。'})
                return
            from veil.brain.brain_p4_api import run_consolidation
            res = run_consolidation(self.hub, force=raw_force)
            code = 200 if res.get('ok') or res.get('status') in ('skipped', 'budget_exhausted') else int(res.get('status_code') or 500)
            self._send(code, res)
        elif path == '/api/brain/experience-feedback':
            from veil.brain import p7_console
            event_ids = body.get('event_ids')
            if not isinstance(event_ids, list) or not all(isinstance(item, str) for item in event_ids):
                self._send(400, {'ok': False, 'error': 'event_ids 必须是字符串数组。'})
                return
            action = str(body.get('action') or 'remove')
            res = p7_console.remove_feedback(
                self.hub, event_ids, action=action, note=str(body.get('note') or ''),
            )
            code = 200 if res.get('ok') else int(res.get('status_code') or 400)
            self._send(code, res)
        elif path == '/api/brain/consolidation/experience':
            from veil.brain.brain_p4_api import decide_consolidation_experience
            res = decide_consolidation_experience(
                self.hub, str(body.get('id') or body.get('candidate_id') or ''),
                str(body.get('action') or ''), note=str(body.get('note') or ''),
            )
            code = 200 if res.get('ok') else int(res.get('status_code') or 400)
            self._send(code, res)
        else:
            self._send(404, {'error': 'not found'})

    def do_POST(self):
        url = urlparse(self.path)
        if url.path.startswith('/game/'):
            self._post_game_score(url)
            return
        if not self._guard(self.headers.get('X-Token')):
            return
        if url.path in ('/api/screen-pop/claim', '/api/screen-pop/event'):
            self._post_screen_pop(url)
            return
        if url.path in MEMORY_CHANGE_PATHS:
            self._post_memory_change(url)
            return
        if url.path == '/api/life':
            self._post_life()
            return
        if url.path == '/api/stickers/upload':
            self._post_sticker_upload()
            return
        if url.path == '/api/media':
            self._post_media()
            return
        if url.path == '/api/transcribe':
            self._post_transcribe()
            return
        if url.path == '/api/voice':
            self._post_voice()
            return
        try:
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_BODY:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._send(400, {'error': 'bad request'})
            return
        if url.path == '/api/message/action':
            self._post_message_action(body)
            return
        if url.path == '/api/stickers':
            self._post_stickers(body)
        elif url.path in ('/api/models', '/api/models/use', '/api/models/fetch'):
            self._post_models(url, body)
        elif url.path.startswith('/api/brain/'):
            self._post_brain(url, body)
        elif url.path == '/api/pending-approvals':
            try:
                self._send(200, {'ok': True, 'item': self.hub.decide_pending(body)})
            except UserError as exc:
                self._send(409 if '已经' in str(exc) or '不在了' in str(exc) else 400, {'error': str(exc)})
        elif url.path == '/api/diagnostics/memory-review':
            from veil.server.settings_notices import memory_review_action
            memory_review_action(self, body)
        elif url.path in ('/api/diagnostics/handoff', '/api/diagnostics/verify-tool'):
            from veil.server.settings_notices import post_maintenance_action
            post_maintenance_action(self, url.path, body)
        elif route := self._POST_ROUTES.get(url.path):
            handler, takes_body = route
            if takes_body:
                getattr(self, handler)(body)
            else:
                getattr(self, handler)()
        else:
            self._send(404, {'error': 'not found'})

    _POST_ROUTES = {
        '/api/send': ('_post_send', True),
        '/api/voice/retry': ('_post_voice_retry', True),
        '/api/approve': ('_post_approve', True),
        '/api/stop': ('_post_stop', False),
        '/api/desktop-icons/restore': ('_post_desktop_icons_restore', True),
        '/api/typing': ('_post_typing', True),
        '/api/composing': ('_post_composing', True),
        '/api/request-reply': ('_post_request_reply', False),
        '/api/activity': ('_post_activity', True),
        '/api/glance': ('_post_glance', True),
        '/api/budget/category': ('_post_category_budget', True),
        '/api/mcp': ('_post_mcp', True),
        '/api/quiet-hours': ('_post_quiet_hours', True),
        '/api/experience-memory': ('_post_experience_memory', True),
        '/api/work-checkpoint': ('_post_work_checkpoint', True),
        '/api/voice-style': ('_post_voice_style', True),
        '/api/instructions': ('_post_instructions', True),
        '/api/workbench': ('_post_workbench', True),
        '/api/windows-apps': ('_post_windows_apps', True),
        '/api/peter-page': ('_post_peter_page', True),
        '/api/exit': ('_post_exit', False),
    }

    _GET_ROUTES = {
        '/api/stickers': ('_get_stickers', False),
        '/api/life': ('_get_life', False),
        '/api/workbench': ('_get_workbench', False),
        '/api/windows-apps': ('_get_windows_apps', False),
        '/api/peter-page': ('_get_peter_page', False),
        '/api/instructions': ('_get_instructions', False),
        '/api/diagnostics/overview': ('_get_diagnostics_overview', False),
        '/api/diagnostics/links': ('_get_diagnostics_links', False),
        '/api/desktop-icons/snapshots': ('_get_desktop_icon_snapshots', False),
        '/api/events': ('_get_events', True),
        '/api/mcp': ('_get_mcp', True),
        '/api/request-snapshots': ('_get_request_snapshots', True),
        '/api/request-snapshot': ('_get_request_snapshot', True),
        '/api/diagnostics/issues': ('_get_diagnostics_issues', True),
        '/api/diagnostics/trace': ('_get_diagnostics_trace', True),
        '/api/diagnostics/report': ('_get_diagnostics_report', True),
        '/api/screen-pop/next': ('_get_screen_pop_next', True),
    }
