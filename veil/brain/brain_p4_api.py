"""P4: Read-only Brain management service — overview, library view, growth reports, and layer controls.

All SQLite queries live in veil.brain.storage.brain_read and veil.brain.brain_growth.
This module only unpacks HTTP/Hub context, formats presentation labels, and combines service snapshots.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from veil.brain.brain_growth import (
    compute_line_diff, growth_report_data, growth_statistics, growth_window, memory_changes,
)
from veil.brain.brain_health import health_period_lines, load_latest_report
from veil.brain.profile_maintenance import cognition_budget_for
from veil.brain.recall.recall_rotation import settings as load_rot_settings
from veil.brain.storage.brain_read import (
    BrainRead, memory_revision, query_library, query_overview_snapshot,
)
from veil.brain.storage.primitives import json_load as _json_load
from veil.core.agent_types import UserError

_OP_LABELS = {
    'add': '新增记忆', 'create': '新增记忆', 'insert': '新增记忆',
    'edit': '修订记忆', 'update': '修订记忆', 'panel_edit': '档案编辑',
    'archive': '移入归档', 'unarchive': '恢复活跃', 'restore': '恢复活跃',
    'merge': '合并记忆', 'dream': '夜间整理', 'experience': '经历提炼',
}
_STATUS_LABELS = {
    'ok': '已完成', 'success': '已完成', 'done': '已完成',
    'pending': '处理中', 'failed': '未完成', 'error': '异常',
}
_EVENT_KIND_LABELS = {'event-op': '事件整理', 'event-update': '事件更新', 'event-dream-report': '经历梳理'}
_DREAM_OUTCOMES = {
    'succeeded': ('已完成', '本轮经历梳理已完成。'),
    'pending': ('待处理', '仍有待处理的经历。'),
    'partial': ('部分完成', '已处理部分经历，仍有事项待处理。'),
    'failed': ('失败', '本轮经历梳理未完成。'),
}
_LEARNED_TOOL_LABELS = {
    'save_facts': '更新习得认知', 'save_growth': '更新成长记录',
    'save_relationship': '更新关系底座', 'save_ongoing': '更新进行中事项',
    'confirm_relationship': '确认关系底座', 'veto_relationship': '否决关系底座',
    'restore_relationship': '恢复关系底座', 'lan_edit': '人工编辑',
}


def _hub_ctx(hub):
    chat = getattr(hub, 'chat', None)
    cfg, store = getattr(chat, 'cfg', None), getattr(chat, 'store', None)
    data_root = getattr(hub, 'data_root', None) or (getattr(store, 'root', None) if store is not None else None)
    return chat, cfg, store, data_root


def _brain_db_path(hub):
    chat, cfg, store, _ = _hub_ctx(hub)
    auth = getattr(getattr(chat, 'memory', None), 'brain_authority', None)
    if auth is not None and getattr(auth, 'db_path', None):
        return Path(auth.db_path)
    if cfg is not None and store is not None:
        candidate = Path(store.root) / cfg.id / 'brain.db'
        if candidate.is_file():
            return candidate
    return None


def _with_consolidator(hub, fn, *, unavailable, on_error):
    cons = getattr(getattr(hub, 'chat', None), 'consolidation', None)
    if cons is None:
        return unavailable
    try:
        return fn(cons)
    except Exception as exc:
        return on_error(exc)


def consolidation_status(hub, *, runs_limit=12, experience_page=1, experience_limit=100):
    return _with_consolidator(
        hub,
        lambda c: c.status(runs_limit=runs_limit, experience_page=experience_page, experience_limit=experience_limit),
        unavailable={'available': False, 'error': '认知巩固模块未就绪'},
        on_error=lambda exc: {'available': False, 'error': type(exc).__name__},
    )


def set_consolidation_settings(hub, values, *, expected_revision=None):
    return _with_consolidator(
        hub,
        lambda c: {**c.update_settings(values if isinstance(values, dict) else {}, expected_revision=expected_revision),
                   'status': c.status()},
        unavailable={'ok': False, 'error': '认知巩固模块未就绪', 'status_code': 503},
        on_error=lambda exc: {'ok': False, 'error': type(exc).__name__, 'status_code': 500},
    )


def run_consolidation(hub, *, force=False):
    return _with_consolidator(
        hub,
        lambda c: {**c.run_once(trigger='manual', force=bool(force)), 'consolidation': c.status()},
        unavailable={'ok': False, 'error': '认知巩固模块未就绪', 'status_code': 503},
        on_error=lambda exc: {'ok': False, 'error': type(exc).__name__, 'status_code': 500},
    )


def memory_sha256(hub, memory_id, *, full=False):
    return memory_revision(_brain_db_path(hub), memory_id, full=full)


def _recalled_counts_for(hub):
    counts = Counter()
    chat, cfg, store, _ = _hub_ctx(hub)
    if not (chat and store and cfg):
        return counts

    def tail(name):
        try:
            return store.read_tail(f'{cfg.id}/{name}', 200)
        except (OSError, ValueError, UserError):
            return ()

    counts.update(k for row in tail('context-log.jsonl')
                  if row.get('recall_basis') != 'preflight' for k in row.get('memory_ids') or ())
    for row in tail('recall-diagnostics.jsonl'):
        delivery = row.get('lifecycle') or {}
        if delivery.get('delivered'):
            counts.update(delivery.get('received') or ())
    return counts


def _int_param(query_params, key, default, lo, hi):
    try:
        return max(lo, min(hi, int(query_params.get(key, [str(default)])[0] or default)))
    except ValueError:
        return default


def library(hub, query_params):
    """Serve full searchable, filterable, sortable, paginated Memory Library from brain.db."""
    return query_library(
        _brain_db_path(hub),
        exact_id=query_params.get('id', [''])[0],
        q=(query_params.get('q', [''])[0] or ''),
        status=(query_params.get('status', ['active'])[0] or 'active').strip(),
        kind=(query_params.get('kind', ['all'])[0] or 'all').strip(),
        source=(query_params.get('source', ['all'])[0] or 'all').strip(),
        sort=(query_params.get('sort', ['updated'])[0] or 'updated').strip(),
        limit=_int_param(query_params, 'limit', 100, 1, 200),
        offset=_int_param(query_params, 'offset', 0, 0, 2**63 - 1),
        recalled_counts=_recalled_counts_for(hub),
    )


def _format_activities(journal, mem_bodies, ver_history, event_ledger):
    activities = []
    for jr in journal:
        op = (jr['operation'] or '').strip().lower()
        if op in ('noop', 'heartbeat', 'index_sync'):
            continue
        detail, mid = _json_load(jr['detail_json'], {}), jr['memory_id'] or ''
        info = mem_bodies.get(mid, {})
        op_label = _OP_LABELS.get(op, '记忆变更')
        status_label = _STATUS_LABELS.get(str(jr['status'] or '').lower(), '已完成')
        source = detail.get('source') or ('经历整理' if 'experience' in op else ('档案编辑' if 'panel' in op else '日常对话'))
        curr = detail.get('content') or (info.get('body') or '').strip()
        vers = ver_history.get(mid, [])
        prev = (vers[1] if len(vers) >= 2 and vers[0] == curr else vers[0]) if vers else ''
        diff = (compute_line_diff(prev, curr) if prev and curr and prev != curr
                else ([f'+ {ln}' for ln in curr.splitlines()[:8]] if op in ('add', 'create', 'insert') and curr else []))
        activities.append({
            'time': jr['time'] or '', 'kind': op or 'write', 'kind_label': op_label,
            'title': f"{op_label} · {detail.get('title') or info.get('title') or mid or '记忆变更'}",
            'meta': f"{source} · {status_label} · {jr['time'] or ''}", 'memory_id': mid, 'source': source,
            'detail': detail.get('reason') or (info.get('why_remembered') or '').strip() or f'{op_label}已同步写入记忆库',
            'content': curr, 'diff': diff,
        })
    for lr in event_ledger:
        payload = _json_load(lr['payload_json'], {})
        k_label = _EVENT_KIND_LABELS.get(lr['kind'], '事件记录')
        status, fallback = '已完成', '事件时间线已更新'
        if lr['kind'] == 'event-dream-report':
            outcome = payload.get('outcome') or ('failed' if payload.get('error') else ('succeeded' if payload.get('fixed') is not None else ''))
            status, fallback = _DREAM_OUTCOMES.get(outcome, ('结果未记录', '旧记录没有保存梳理结果。'))
        summary = payload.get('summary') or payload.get('note') or payload.get('action') or fallback
        activities.append({
            'time': lr['at'] or '', 'kind': 'event', 'kind_label': k_label,
            'title': f"{k_label} · {payload.get('title') or lr['event_id'] or '共同经历'}",
            'meta': f"共同经历 · {status} · {lr['at'] or ''}", 'status_label': status,
            'event_id': lr['event_id'] or '', 'source': '共同经历整理',
            'detail': summary, 'content': payload.get('story') or summary, 'diff': [],
        })
    activities.sort(key=lambda x: x.get('time', ''), reverse=True)
    return activities[:15]


def _overview_database(db):
    counts = {**dict.fromkeys(('active', 'pinned', 'archived', 'tombstones', 'pending_vector',
                               'events_total', 'events_pending_story', 'events_pending_review',
                               'week_added', 'week_updated'), 0), 'by_bucket': {}, 'by_type': {}}
    if db is None or not db.is_file():
        return counts, [], growth_statistics(db, '30d')
    with BrainRead(db) as reader:
        reader.connection.execute('BEGIN')
        growth = growth_statistics(db, '30d', connection=reader.connection)
        db_counts, journal, mem_bodies, ver_history, event_ledger = query_overview_snapshot(reader.connection)
    summary = growth['summary']
    counts.update(active=summary['total_active'], archived=summary['total_archived'],
                  by_bucket=summary['by_bucket'], by_type=summary['by_type'], **db_counts)
    return counts, _format_activities(journal, mem_bodies, ver_history, event_ledger), growth


def overview(hub):
    """Aggregate read-only P4 overview: counts, initial growth, memory-layer status, activities, and health summary."""
    chat, cfg, _, data_root = _hub_ctx(hub)
    db = _brain_db_path(hub)
    counts, activities, growth = _overview_database(db)
    g_days = growth['days']
    last7, last28 = g_days[-7:], g_days[-28:]
    trend_7d = [{'label': d['label'], 'date': d['date'], 'added': d['added'], 'updated': d['updated']} for d in last7]
    week = growth_window(growth, 7)
    counts.update(week_added=week['summary']['actual_added'], week_updated=week['summary']['actual_updated'])
    trend_30d = [{'label': f'第{w + 1}周', 'added': sum(d['added'] for d in last28[w * 7:(w + 1) * 7]),
                  'updated': sum(d['updated'] for d in last28[w * 7:(w + 1) * 7])} for w in range(4)]

    mem = getattr(chat, 'memory', None)
    exp_s = chat.experience.status() if getattr(chat, 'experience', None) is not None else {'enabled': False, 'available': False}
    judge_s = mem.judge.status() if getattr(mem, 'judge', None) is not None else {'enabled': False, 'available': False}
    learned_s = chat.profile.status(with_text=False) if chat and hasattr(getattr(chat, 'profile', None), 'status') else {}
    cog_budget = cognition_budget_for(learned_s)
    j_open, j_on, e_on = bool(judge_s.get('breaker_open')), bool(judge_s.get('enabled')), bool(exp_s.get('enabled'))

    layers = [
        {'id': 'core', 'name': '核心记忆存储', 'enabled': True, 'ready': bool(db and db.is_file()), 'running': True,
         'protected': True, 'protected_reason': '核心记忆存储底座，关闭将导致记忆读写不可用',
         'tone': 'good', 'status_text': '受保护 · 运行中', 'detail': '主记忆库 · 读写正常'},
        {'id': 'vector', 'name': '向量混合索引', 'enabled': True, 'ready': counts['pending_vector'] == 0, 'running': True,
         'protected': True, 'protected_reason': '与混合检索管线绑定，异常时自动切换关键词保底',
         'tone': 'warn' if counts['pending_vector'] else 'good',
         'status_text': f"待补索引 {counts['pending_vector']} 条" if counts['pending_vector'] else '受保护 · 就绪',
         'detail': '语义向量 + 关键词混合检索 · 降级自动保底'},
        {'id': 'experience', 'name': '自动经历整理', 'enabled': e_on, 'ready': bool(exp_s.get('available')),
         'running': e_on and bool(exp_s.get('available')), 'protected': False, 'tone': 'good' if e_on else '',
         'status_text': '已启用 · 就绪' if e_on else '已关闭', 'toggle_key': 'experience',
         'detail': f"待整理 {exp_s.get('pending_chars') if exp_s.get('pending_chars') is not None else '未知'} / {exp_s.get('min_chars', 3000)} 字 · 今日 ¥{exp_s.get('spent_today', '0')}"},
        {'id': 'judge', 'name': '想起判官', 'enabled': j_on, 'ready': bool(judge_s.get('available')) and not j_open,
         'running': j_on and not j_open, 'protected': False, 'toggle_key': 'judge',
         'tone': 'warn' if j_open else ('good' if j_on else ''),
         'status_text': '已熔断暂停' if j_open else ('已启用 · 运行中' if j_on else '已关闭'),
         'detail': f"今日 ¥{judge_s.get('spent_today', '0')} · {'运行熔断中' if j_open else '状态正常'}"},
        {'id': 'cognition', 'name': '关系底座与习得认知', 'enabled': bool(learned_s.get('available', True)),
         'ready': bool(learned_s.get('available', True)) and not learned_s.get('capacity_degraded'),
         'running': True, 'protected': True, 'protected_reason': '每轮人格与关系上下文底座，受保护不可关闭',
         'tone': 'warn' if learned_s.get('capacity_degraded') else 'good', 'status_text': '已启用 · 就绪 · 每轮注入',
         'detail': f"四区独立预算 {cog_budget['used_bytes']} / {cog_budget['max_bytes']} B",
         'budget_used': cog_budget['used_bytes'], 'budget_max': cog_budget['max_bytes']},
    ]

    if mem is not None and hasattr(mem, 'association_status'):
        assoc = mem.association_status()
    else:
        mem_cfg = getattr(cfg, 'memory', None) if cfg is not None else {}
        recall_on = bool((mem_cfg or {}).get('enabled', True))
        on_flag = bool(load_rot_settings(mem_cfg).get('association_enabled', True))
        assoc = {'available': True, 'recall_enabled': recall_on, 'enabled': on_flag,
                 'effective_mode': 'judge' if recall_on and on_flag else 'disabled'}
    assoc_on = bool(assoc.get('enabled', True))
    assoc = {
        **assoc, 'status_text': '已启用 · 由召回判官统一选择' if assoc_on else '已关闭',
        'controls': [{'id': 'association', 'name': '联想候选', 'enabled': assoc_on, 'tone': 'good' if assoc_on else '',
                      'status_text': '已启用 · 下一轮生效' if assoc_on else '已关闭',
                      'detail': '只扩展候选；是否想起及如何使用由模型判断',
                      'toggle_key': 'association', 'effective_mode': assoc.get('effective_mode', 'judge')}],
    }
    latest_health = load_latest_report(data_root, cfg.id) if (data_root is not None and cfg is not None) else None
    recall_config = None
    if cfg is not None:
        try:
            from veil.core.config_registry import recall_runtime_overview
            recall_config = recall_runtime_overview(cfg, mem)
        except Exception:
            recall_config = None
    cs = consolidation_status(hub, runs_limit=3, experience_limit=1)
    cons_summary = {k: cs[k] for k in ('available', 'error', 'settings', 'revision',
                                       'effective', 'budget', 'totals', 'policy_version') if k in cs}
    return {
        'schema_version': 1, 'source': 'brain.db', 'counts': counts,
        'trends': {'7d': trend_7d, '30d': trend_30d}, 'growth': week, 'layers': layers, 'activities': activities,
        'experience': exp_s, 'recall_judge': judge_s, 'recall_association': assoc,
        'recall_config': recall_config, 'consolidation': cons_summary,
        'health_summary': latest_health.get('summary') if latest_health else None,
        'health_scanned_at': latest_health.get('scanned_at') if latest_health else None,
    }


def _format_learned_snapshot(raw):
    if not raw:
        return ''
    parsed = _json_load(raw, None) if isinstance(raw, str) else (raw if isinstance(raw, dict) else None)
    if not isinstance(parsed, dict):
        return str(raw)
    parts = []
    for key, label in (('facts', '习得认知'), ('growth', '成长记录')):
        block = parsed.get(key)
        text = (block.get('text') or '').strip() if isinstance(block, dict) else ''
        if text:
            parts.append(f'[{label}]\n' + text)
    for key, label in (('relationship', '关系底座'), ('ongoing', '进行中事项')):
        items = parsed.get(key, {}).get('items') if isinstance(parsed.get(key), dict) else None
        lines = [f"- ({it.get('status') or 'active'}) {it.get('text') or ''}" for it in (items or []) if isinstance(it, dict)]
        if lines:
            parts.append(f'[{label}]\n' + '\n'.join(lines))
    return '\n\n'.join(parts)


def learned_versions(hub):
    profile = getattr(getattr(hub, 'chat', None), 'profile', None)
    raw_items = profile.read_version_history() if hasattr(profile, 'read_version_history') else []
    if not isinstance(raw_items, list):
        return []
    enriched = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        tool = str(row.get('tool') or row.get('action') or '')
        row.setdefault('reason', '')
        if not row['reason']:
            row['reason'] = _LEARNED_TOOL_LABELS.get(tool) or tool or '自动更新'
        if not row.get('diff') and ('before' in row or 'after' in row):
            before_txt, after_txt = _format_learned_snapshot(row.get('before')), _format_learned_snapshot(row.get('after'))
            row.update(before_text=before_txt, after_text=after_txt)
            if before_txt != after_txt:
                row['diff'] = compute_line_diff(before_txt, after_txt)
        enriched.append(row)
    return enriched


def toggle_layer(hub, layer_id, enabled):
    """Persistently toggle a safe, controllable memory layer and read back verified state."""
    chat, cfg, _, _ = _hub_ctx(hub)
    if cfg is None:
        return {'ok': False, 'error': '未找到角色配置', 'status_code': 400}
    if layer_id in ('core', 'vector', 'cognition'):
        return {'ok': False, 'error': '该层属于核心受保护机制，不支持独立关闭', 'status_code': 400}
    enabled = bool(enabled)
    mem = getattr(chat, 'memory', None)
    targets = {
        'experience': (getattr(chat, 'experience', None), 'set_enabled', '自动经历整理'),
        'judge': (getattr(mem, 'judge', None), 'set_enabled', '想起判官'),
        'association': (mem, 'set_association_enabled', '联想候选'),
    }
    if layer_id not in targets:
        return {'ok': False, 'error': f'未知的记忆层: {layer_id}', 'status_code': 404}
    obj, method, label = targets[layer_id]
    if obj is None or not hasattr(obj, method):
        return {'ok': False, 'error': f'{label}模块未就绪或不支持持久化开关', 'status_code': 503}
    try:
        res = getattr(obj, method)(enabled)
        if layer_id == 'association':
            return {'ok': True, 'layer_id': layer_id, 'enabled': bool(res['enabled']),
                    'effective_mode': res['effective_mode'], 'recall_association': res,
                    'persisted': True, 'persistence_path': res.get('persistence_path', '')}
        return {'ok': True, 'layer_id': layer_id, 'enabled': bool(obj.status().get('enabled')), 'persisted': True}
    except Exception as exc:
        return {'ok': False, 'error': f'切换失败: {exc}', 'status_code': 500}


def growth_analysis(hub, range_key='7d', from_date='', to_date=''):
    return growth_statistics(_brain_db_path(hub), range_key, from_date, to_date)


def day_changes(hub, date_str):
    target = (date_str or '')[:10]
    changes, logs = memory_changes(_brain_db_path(hub), target, target)
    return {'date': target, 'changes': changes, 'maintenance_logs': logs}


def generate_growth_report(hub, from_date='', to_date='', include_content=True, include_health=False, fmt='full'):
    """Deterministic local Markdown report for memory growth & changes (no paid LLM calls)."""
    data, changes = growth_report_data(_brain_db_path(hub), 'custom' if (from_date and to_date) else '7d',
                                       from_date, to_date, fmt != 'summary')
    s = data['summary']
    lines = [
        '# VEIL Brain · 记忆增长与变更报告',
        f"- 统计范围：{s['from_date']} 至 {s['to_date']}", f"- 生成时间：{s['last_updated_at']}",
        f"- 报告模式：{'完整开发诊断报告（无静默截断）' if fmt != 'summary' else '摘要报告'}",
        '- 生成方式：本地确定性统计（未调用付费模型，已排除凭据与敏感配置）', '',
        '## 1. 存量与增长统计',
        f"- 累计创建记忆：{s['total_created']} 条（当前活跃 {s['total_active']} 条，已归档 {s['total_archived']} 条，已删除 {s['total_deleted']} 条，共同经历 {s['total_events']} 个）",
        f"- 所选范围实际新增：{s['actual_added']} 条", f"- 所选范围修订次数：{s['actual_updated']} 次",
        f"- 所选范围归档 / 恢复 / 删除：{s['actual_archived']} / {s['actual_restored']} / {s['actual_deleted']} 条",
        f"- 所选范围活跃净增长：{s['net_growth']:+d} 条",
        f"- 事件故事：新建 {s['events_created']} 个 · 延续更新 {s['events_updated']} 次",
    ]
    if s.get('history_incomplete'):
        lines.append(f"- 历史完整性提示：{s['history_incomplete_reason']}")
    if fmt != 'summary':
        lines.extend(['', '## 2. 逐日变更明细'])
        lines.extend(
            f"- {d['date']}：新增 {d['added']} / 修订 {d['updated']} / 归档 {d['archived']} / 恢复 {d['restored']} / "
            f"删除 {d['deleted']} / 事件新建 {d['events_created']} / 事件更新 {d['events_updated']}（净增长 {d['net_growth']:+d}）"
            for d in data['days'] if any(d[k] for k in ('added', 'updated', 'archived', 'restored', 'deleted', 'events_created', 'events_updated'))
        )
        lines.extend(['', '## 3. 记忆与事件变更详情及技术证据'])
        for c in sorted(changes, key=lambda c: c['time'][:10]):
            lines.append(f"### [{c['kind_label']}] {c.get('title') or c.get('memory_id') or c.get('event_id')} ({c.get('time')})")
            if c.get('memory_id'):
                lines.append(f"- 记忆 ID: `{c['memory_id']}`")
            if c.get('event_id'):
                lines.append(f"- 事件 ID: `{c['event_id']}`" + (f" · 阶段 ID: `{c['stage_id']}`" if c.get('stage_id') else ''))
            lines.append(f"- 来源证据: {c.get('source') or '账本未记录'}")
            lines.append(f"- 写入/变更原因: {c.get('reason') or '账本未记录具体原因'}")
            if c.get('diff'):
                lines.append(f"- 版本差异（{len(c['diff'])} 行）:")
                if include_content:
                    lines.append('```diff\n' + '\n'.join(c['diff']) + '\n```')
            if include_content:
                for key, label in (('old_content', '修改前内容'), ('content', '正文内容')):
                    if c.get(key):
                        lines.append(f"- {label}:\n```text\n{c[key]}\n```")
        if not changes:
            lines.append('- 所选时间范围内无具体记忆或事件变更记录。')
    if include_health:
        _, cfg, _, data_root = _hub_ctx(hub)
        latest = load_latest_report(data_root, cfg.id) if (data_root and cfg) else None
        lines.extend(['', '## 4. 关联健康巡检摘要'])
        if latest:
            l_from, l_to = latest.get('from_date') or '', latest.get('to_date') or ''
            hs = latest.get('summary') or {}
            lines.append(
                f"- 日期范围匹配：{l_from} 至 {l_to}" if (l_from == s['from_date'] and l_to == s['to_date'])
                else f"- 日期范围不匹配：所选范围为 {s['from_date']} 至 {s['to_date']}，最近一次巡检覆盖范围为 {l_from or '全部'} 至 {l_to or '最新'}（不能替代所选范围巡检）"
            )
            lines.append(
                f"- 巡检状态：{hs.get('status_label') or hs.get('status', 'unknown')} · "
                f"错误 {int(hs.get('error_count') or 0)} / 关注 {int(hs.get('warn_count') or 0)} · 巡检时间：{latest.get('scanned_at', '未知')}"
            )
            if latest.get('incomplete') or hs.get('incomplete'):
                lines.append('- 缺失检查提示：该次巡检因超时未完成全部检查项，未执行项不等同通过。')
            if (period := latest.get('period') or {}).get('requested'):
                lines.append(f"- 指定期间（{l_from or '最早'} 至 {l_to or '最新'}）：")
                lines.extend(health_period_lines(period, details=False))
        else:
            lines.append('- 暂无健康巡检报告（尚未执行过只读巡检）。')
    return {'ok': True, 'markdown': '\n'.join(lines), 'summary': s}
