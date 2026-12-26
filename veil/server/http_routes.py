"""Compose desktop API routes and handle memory, persona and diagnostics."""

import json
import logging
import sqlite3
import threading

from veil.brain import brain_health
from veil.brain import brain_p4_api as brain
from veil.brain.profile_maintenance import cognition_budget_for
from veil.brain.recall import recall_reports
from veil.core.agent_types import UserError, identity_text, user_name
from veil.persona import persona_versions
from veil.server import settings_notices
from veil.server.http_chat import ChatRoutes
from veil.server.http_contract import (
    MAX_BODY,
    MEMORY_EDIT_BODY_LIMIT,
    http_response,
)
from veil.server.http_contract import (
    PETER_PAGE_BODY_LIMIT as PETER_PAGE_BODY_LIMIT,
)
from veil.server.http_contract import (
    SECURITY_HEADERS as SECURITY_HEADERS,
)
from veil.server.http_workspace import WorkspaceRoutes
from veil.system import diagnostics, request_snapshots
from veil.tools.tool_facts import (
    unresolved_autonomous_actions,
    unresolved_foreground_actions,
)

logger = logging.getLogger(__name__)
profile_page_write_lock = threading.Lock()

MEMORY_CHANGE_PATHS = ('/api/memory/edit', '/api/memory/delete', '/api/memory/versions',
                       '/api/memory/restore-version', '/api/memory/archive',
                       '/api/memory/unarchive',
                       '/api/memory/lock', '/api/memory/seen', '/api/memory/event/split',
                       '/api/memory/event/move')


class ApiRoutes(ChatRoutes, WorkspaceRoutes):
    """Build HTTP responses from the bound application hub."""

    def _get_health(self):
        return http_response(200, {'name': self.hub.name, 'character_name': self.hub.name,
                         'user_name': user_name(getattr(self.hub.chat, 'cfg', None)), 'ready': self.hub.ready, 'stopped': self.hub.stopped})

    def _get_memory(self, url, query):
        if url.path == '/api/memory/library':
            try:
                result = brain.library(self.hub, query)
                if query.get('id', [''])[0] and not result['items']:
                    return http_response(404, {'error': '找不到这条记忆。'})
                else:
                    return http_response(200, result)
            except sqlite3.Error:
                return http_response(503, {'error': 'Brain 数据库暂时无法读取，请稍后重试。'})
        if self.hub.memory_tools is None:
            return http_response(404, {'error': 'Memory is not available.'})
        if url.path == '/api/memory/events':
            events = getattr(self.hub.memory_tools, 'events', None)
            items = []
            if events is not None:
                items = [{key: event.get(key) for key in
                          ('event_id', 'title', 'status', 'first_at', 'last_at', 'stage_count', 'confidence',
                           'story_pending', 'dirty', 'pending_review', 'story_source',
                           'first_at_known', 'last_at_known')}
                         for event in events.visible_events()]
            return http_response(200, {'items': items, 'count': len(items)})
        if url.path == '/api/memory/event':
            events = getattr(self.hub.memory_tools, 'events', None)
            event_id = query.get('id', [''])[0]
            detail = events.detail(event_id) if events is not None and event_id else None
            if detail:
                mem_id = detail.get('memory_id')
                if mem_id and hasattr(self.hub.memory_tools, 'memory'):
                    title = self.hub.memory_tools.memory.title_for(mem_id) or mem_id
                    detail.setdefault('linked_memories', [{'memory_id': mem_id, 'title': title}])
            return http_response(200, detail) if detail else http_response(404, {'error': '没有这段经历。'})
        memory_id = query.get('id', [''])[0]
        try:
            offset = int(query.get('offset', ['0'])[0])
        except (TypeError, ValueError):
            return http_response(400, {'error': 'Invalid memory offset.'})
        args = {'memory_id': memory_id, 'offset': offset}
        version = query.get('version', [None])[0]
        if version is not None:
            args['version'] = version
        rendered, state, _ = self.hub.memory_tools.invoke('read_memory', args)
        if state != '成功':
            return http_response(404 if state == '被拒绝' else 503, {'error': rendered})
        else:
            try:
                return http_response(200, json.loads(rendered))
            except (TypeError, ValueError):
                return http_response(503, {'error': 'Brain memory could not be read right now.'})

    def _post_memory_change(self, url, body=None):
        try:
            if body is None:
                limit = MEMORY_EDIT_BODY_LIMIT if url.path == '/api/memory/edit' else 64 * 1024
                body = self._read_json_body(limit)
            if not isinstance(body, dict) or not isinstance(body.get('id'), str):
                raise ValueError
        except (ValueError, TypeError, UnicodeError):
            return http_response(400, {'error': '无效请求。'})
        if self.hub.memory_tools is None:
            return http_response(404, {'error': '记忆服务暂不可用。'})
        try:
            tools = self.hub.memory_tools
            extra = {}
            if url.path in ('/api/memory/edit', '/api/memory/restore-version'):
                expected_sha = body.get('expected_sha256')
                if not isinstance(expected_sha, str) or not expected_sha:
                    return http_response(400, {'error': '缺少内容校验值，请刷新记忆页后重试。'})
            if url.path == '/api/memory/edit':
                current_sha = brain.memory_sha256(self.hub, body['id'], full=expected_sha.startswith('v2:'))
                if not current_sha:
                    return http_response(409, {
                        'error': '这条记忆当前读不到（可能已被删除），这次没有保存。',
                        'conflict': True,
                    })
                if current_sha != expected_sha:
                    return http_response(409, {
                        'error': '这段记忆在你编辑期间已被更新，请刷新核对后再保存（你的草稿仍保留）。',
                        'conflict': True,
                        'server_sha256': current_sha,
                    })
                ok, message = tools.panel_edit(body['id'], body.get('changes') or {}
                                               if isinstance(body.get('changes'), dict) else {},
                                               expected_sha256=expected_sha)
            elif url.path == '/api/memory/delete':
                ok, message = tools.panel_delete(body['id'])
            elif url.path == '/api/memory/versions':
                versions = tools.panel_versions(body['id'], compare=True)
                extra = {'versions': versions or []}
                ok, message = versions is not None, '这条记忆不存在或已经删除。'
            elif url.path == '/api/memory/restore-version':
                index = body.get('index')
                ok, message = (tools.panel_restore_version(body['id'], index, expected_sha256=expected_sha)
                               if type(index) is int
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
        return http_response(200 if ok else 409, {'ok': True, 'message': message, **extra} if ok else {'error': message})

    def _get_memory_review(self):
        return http_response(*settings_notices.memory_review_action(self.hub))

    def _post_memory_review(self, body):
        return http_response(*settings_notices.memory_review_action(self.hub, body))

    def _post_experience_memory(self, body):
        enabled = body.get('enabled')
        experience = getattr(self.hub.chat, 'experience', None)
        if experience is None:
            return http_response(409, {'error': 'unavailable'})
        else:
            try:
                if 'daily_budget_cny' in body:
                    experience.set_daily_budget(body['daily_budget_cny'])
                elif isinstance(enabled, bool):
                    experience.set_enabled(enabled)
                else:
                    return http_response(400, {'error': 'enabled or daily_budget_cny required'})
                return http_response(200, {'ok': True, 'experience': experience.status()})
            except ValueError as exc:
                return http_response(400, {'error': str(exc)})
            except (OSError, UserError) as exc:
                return http_response(500, {'error': str(exc)})

    def _get_brain(self, url, query):
        path = url.path
        if path in ('/api/brain/health', '/api/brain/health/export'):
            return self._get_brain_health(query, export=path.endswith('/export'))
        params = {key: values[0] for key, values in query.items()}
        date = params.get('date', '')
        try:
            if path == '/api/brain/overview':
                if url.query:
                    return http_response(400, {'error': 'Brain 总览不接受查询参数。'})
                result = brain.overview(self.hub)
            elif path == '/api/brain/day-changes':
                result = brain.day_changes(self.hub, date)
            elif path == '/api/brain/growth':
                result = brain.growth_analysis(self.hub, range_key=params.get('range', '7d'),
                    from_date=params.get('from_date', ''), to_date=params.get('to_date', ''))
            elif path == '/api/brain/growth-report':
                result = brain.generate_growth_report(self.hub,
                    from_date=params.get('from_date', ''), to_date=params.get('to_date', ''),
                    include_content=params.get('include_content') not in ('0', 'false', 'False'),
                    include_health=params.get('include_health') in ('1', 'true', 'True'),
                    fmt=params.get('format', 'full'))
            elif path == '/api/brain/recall-turns':
                try:
                    page, limit = int(params.get('page', 1)), int(params.get('limit', 20))
                except ValueError:
                    return http_response(400, {'error': '分页参数 page 与 limit 必须为整数。'})
                result = recall_reports.recall_turns(self.hub, page=page, limit=limit, date=date,
                    purpose=params.get('purpose', ''), model=params.get('model', ''), status=params.get('status', ''))
            elif path == '/api/brain/recall-report':
                result = recall_reports.recall_turn_report(self.hub, params.get('request_id', ''))
            elif path == '/api/brain/consolidation':
                try:
                    runs = max(1, min(50, int(params.get('limit', 12))))
                    page = max(1, int(params.get('experience_page', 1)))
                    limit = max(1, min(500, int(params.get('experience_limit', 100))))
                except ValueError:
                    return http_response(400, {'error': 'limit / experience_page / experience_limit 必须为整数。'})
                result = brain.consolidation_status(self.hub, runs_limit=runs, experience_page=page, experience_limit=limit)
            else:
                return http_response(404, {'error': 'not found'})
        except sqlite3.Error:
            return http_response(503, {'error': 'Brain 数据库暂时无法读取，请稍后重试。'})
        except UserError as exc:
            return http_response(503, {'error': str(exc)})
        except ValueError as exc:
            return http_response(400, {'error': str(exc)})
        return http_response(200, result)

    def _post_brain(self, url, body):
        path = url.path
        if path == '/api/brain/health/scan':
            return self._post_brain_health_scan(body)
        elif path == '/api/brain/health/settings':
            return self._post_brain_health_settings(body)
        elif path == '/api/brain/layer-toggle':
            res = brain.toggle_layer(self.hub, str(body.get('layer_id') or ''), bool(body.get('enabled')))
            code = 200 if res.get('ok') else int(res.get('status_code') or 400)
            return http_response(code, res)
        elif path == '/api/brain/consolidation/settings':
            values = body.get('values') if isinstance(body.get('values'), dict) else body
            exp_rev = body.get('expected_revision')
            if exp_rev is not None and (type(exp_rev) is bool or not isinstance(exp_rev, int) or exp_rev < 1):
                return http_response(400, {'ok': False, 'error': 'expected_revision 必须是正整数。'})
            if values is body and 'expected_revision' in body:
                values = {k: v for k, v in body.items() if k != 'expected_revision'}
            res = brain.set_consolidation_settings(self.hub, values, expected_revision=exp_rev)
            code = 200 if res.get('ok') else int(res.get('status_code') or 400)
            return http_response(code, res)
        elif path == '/api/brain/consolidation/run':
            raw_force = body.get('force', False)
            if type(raw_force) is not bool:
                return http_response(400, {'ok': False, 'error': 'force 必须是布尔值。'})
            res = brain.run_consolidation(self.hub, force=raw_force)
            code = 200 if res.get('ok') or res.get('status') in ('skipped', 'budget_exhausted') else int(res.get('status_code') or 500)
            return http_response(code, res)
        else:
            return http_response(404, {'error': 'not found'})

    def _health_context(self):
        return brain_health.health_target(self.hub) or (None, None, None, None)

    def _get_brain_health(self, query, *, export=False):
        chat, root, role, _db = self._health_context()
        if chat is None:
            return http_response(503, {'error': '服务尚未就绪。'})
        if export:
            report = brain_health.load_latest_report(root, role)
            if report is None:
                return http_response(404, {'error': '尚未生成健康检查报告，请先执行一次只读检查。'})
            fmt = 'json' if query.get('format', [''])[0] == 'json' else 'markdown'
            return http_response(200, {'schema_version': 1, 'format': fmt, 'text': brain_health.export_report(report, fmt=fmt)})
        try:
            report = brain_health.load_latest_report(root, role, query.get('from', [''])[0], query.get('to', [''])[0])
        except ValueError:
            return http_response(400, {'error': '日期范围格式需为 YYYY-MM-DD。'})
        payload = brain_health.health_report_payload(report, markdown=query.get('format') == ['markdown'])
        return http_response(200, {**payload, 'settings': brain_health.load_health_settings(root, role)})

    def _post_brain_health_scan(self, body):
        target = self._health_context()
        if target[0] is None:
            return http_response(503, {'error': '服务尚未就绪。'})
        try:
            report = brain_health.run_target_health_scan(target, from_date=str(body.get('from') or ''),
                                            to_date=str(body.get('to') or ''))
        except RuntimeError as exc:
            if str(exc) == 'health_scan_in_progress':
                return http_response(409, {'error': '只读健康检查正在进行中，请稍候。'})
            return http_response(503, {'error': '健康检查执行失败。'})
        except ValueError:
            return http_response(400, {'error': '日期参数无效，应为 YYYY-MM-DD。'})
        except sqlite3.Error:
            return http_response(503, {'error': 'Brain 数据库暂时无法读取，健康巡检未完成。'})
        except OSError:
            return http_response(500, {'error': '巡检完成但报告未能完整保存，请检查磁盘权限后重试。'})
        return http_response(200, brain_health.health_report_payload(report, markdown=body.get('format') == 'markdown'))

    def _post_brain_health_settings(self, body):
        chat, data_root, role_id, _db = self._health_context()
        if chat is None:
            return http_response(503, {'error': '服务尚未就绪。'})
        try:
            updated = brain_health.save_health_settings(data_root, role_id, body)
        except ValueError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError:
            return http_response(500, {'error': '巡检设置未能保存，请检查磁盘权限后重试。'})
        return http_response(200, {'schema_version': 1, 'settings': updated})

    def _get_peter_page(self, query):
        try:
            if query == {'view': ['cognition']}:
                profile = getattr(self.hub.chat, 'profile', None)
                learned = profile.status(with_text=True) if profile else None
                try:
                    versions = brain.learned_versions(self.hub)
                except (UserError, OSError, AttributeError, TypeError, ValueError) as exc:
                    logging.getLogger('veil.server.local_http').warning('Cognition version history unavailable: %s', type(exc).__name__)
                    versions = []
                return http_response(200, {
                    'learned': learned, 'versions': versions,
                    'consolidation': brain.consolidation_status(self.hub),
                })
            data = persona_versions.peter_page(self.hub.chat)
            if isinstance(data, dict) and isinstance(data.get('learned'), dict):
                data['learned']['budget'] = cognition_budget_for(data['learned'])
            return http_response(200, data)
        except UserError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError as exc:
            return http_response(500, {'error': identity_text(f'读取 {{character_name}} 页失败：{exc}', getattr(self.hub.chat, 'cfg', None))})

    def _get_peter_page_versions(self):
        return http_response(200, {'items': brain.learned_versions(self.hub)})

    def _post_peter_page(self, body):
        # The page body is only allowed past the normal JSON bound for the optional identity image.
        if not (isinstance(body, dict) and body.get('action') == 'save_identity_reference'):
            if len(json.dumps(body, ensure_ascii=False).encode('utf-8')) > MAX_BODY:
                return http_response(400, {'error': '保存内容过大；请缩短后再试。'})
        try:
            with profile_page_write_lock:
                data = persona_versions.save_peter_page(self.hub.chat, body)
            return http_response(200, data)
        except UserError as exc:
            text = str(exc)
            return http_response(409 if ('又改过' in text or '覆盖' in text) else 400, {'error': text})
        except OSError as exc:
            return http_response(500, {'error': f'保存失败：{exc}'})

    def _get_request_snapshots(self, query):
        chat = self.hub.chat
        if chat is None:
            return http_response(503, {'error': '服务还没准备好。'})
        raw = (query.get('limit') or ['12'])[0]
        limit = max(1, min(40, int(raw))) if str(raw).isdigit() else 12
        return http_response(200, {'items': request_snapshots.recent(chat.store.root, chat.cfg.id, limit, include_unsent=True)})

    def _get_request_snapshot(self, query):
        chat = self.hub.chat
        if chat is None:
            return http_response(503, {'error': '服务还没准备好。'})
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
                return http_response(404, {'error': '这条消息没有关联的请求快照。'})
        elif not request_id:
            return http_response(400, {'error': '缺少 id 或 message_id。'})
        failure = next((row for row in reversed(diagnostics._rows(
            diagnostics.provider_path(chat.store.root, chat.cfg.id), 400))
            if row.get('request_id') == request_id), None)
        failure = (diagnostics.redact_text(str(failure.get('type') or '') + ' · ' +
                   str(failure.get('status') or '') + ' · ' + str(failure.get('detail') or ''))
                   if failure else '')
        bundle = request_snapshots.for_request(chat.store.root, chat.cfg.id, request_id, include_unsent=True)
        if not bundle:
            return http_response(404, {'error': '没有这一轮的快照：可能未生成、已清理或记录失败；无法还原当时的请求。'
                                    + (' 模型失败记录：' + failure if failure else '')})
        bundle['failure'] = failure
        previous = request_snapshots.previous_request(chat.store.root, chat.cfg.id, bundle['steps'][0])
        for record in bundle['steps']:
            record['comparison'] = request_snapshots.comparison(record, previous)
        return http_response(200, bundle)

    def _get_diagnostics(self, query):
        chat = self.hub.chat
        if chat is None:
            return http_response(503, {'error': '服务还没准备好。'})
        action = self.request.url.path.rsplit('/', 1)[-1]
        role, root = chat.cfg.id, self.hub.data_root
        params = {key: values[0] for key, values in query.items()}
        hours = params.get('hours', '')
        hours = diagnostics._clamp_hours(hours) if hours.isdecimal() else 72
        failures_only = params.get('failures') == '1'
        failure = '诊断数据暂时读不到。'
        try:
            if action == 'trace':
                ids = {k: params[k] for k in ('request_id', 'run_id', 'call_id') if params.get(k)}
                if not ids:
                    return http_response(400, {'error': '需要 request_id、run_id 或 call_id 之一。'})
                if not all(map(diagnostics.valid_id, ids.values())):
                    return http_response(400, {'error': '参数不对。'})
                failure = '这一轮的诊断暂时读不到。'
                chain = diagnostics.trace(root, role, **ids)
                fields = ('step', 'kind', 'model', 'created_at', 'estimated_tokens', 'request_structure_bytes',
                          'cache_prefix_bytes', 'cache_prefix_sha256', 'tool_schema_sha256', 'module_chars', 'complete')
                bundle = request_snapshots.for_request(root, role, chain['request_id'], include_unsent=True)
                snapshots = [{**{key: row.get(key) for key in fields}, 'blocks': len(row.get('blocks') or [])}
                             for row in (bundle or {}).get('steps', ())[:8]]
                if snapshots:
                    chain.update(confirmed=True, note='')
                data = {'chain': chain, 'snapshots': snapshots}
            elif action == 'issues':
                raw = params.get('limit', '')
                limit = max(1, min(200, int(raw))) if raw.isdecimal() else 120
                rows = diagnostics.recent_issues(root, role, hours=hours, hub=self.hub, failures_only=failures_only)
                if params.get('module'):
                    rows = [row for row in rows if row['module'] == params['module']]
                data = {'items': rows[:limit], 'total': len(rows)}
            else:
                if action == 'report':
                    issue_id = params.get('id', '')
                    if issue_id and not diagnostics.valid_id(issue_id):
                        return http_response(400, {'error': '参数不对。'})
                    failure = '报告暂时生成不了。'
                    single = params.get('scope') == 'issue'
                    text = diagnostics.report_text(root, role, hub=self.hub,
                                                   hours=hours,
                                                   issue_id=issue_id if single else '',
                                                   failures_only=failures_only)
                    if single and not text:
                        return http_response(404, {'error': '找不到这条异常记录（可能已超出当前时间窗）。'})
                    data = {'text': text, 'characters': len(text)}
                else:
                    data = diagnostics.overview(root, role, hub=self.hub, failures_only=failures_only)
                    if not failures_only and getattr(chat, 'user_notices', None):
                        data['maintenance'] = chat.user_notices.maintenance_items()
                        data['unverified_actions'] = list(unresolved_autonomous_actions(
                            chat.store, role, bg.run_id if (bg := getattr(chat, 'bg', None)) else None, recent_limit=20))
                        if not self.hub.chat_occupied:
                            subagents = getattr(chat.user_notices, 'subagents', None)
                            data['unverified_actions'].extend(unresolved_foreground_actions(
                                chat.store, role, active_subagents=getattr(subagents, 'active', ())))
                    diagnostics.snapshot_if_stale(self.hub.data_root, role, data)
        except Exception:
            logger.exception('diagnostics %s failed', action)
            return http_response(503, {'error': failure})
        return http_response(200, data)
