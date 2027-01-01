"""Read diagnostic facts from the current service and original records."""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from veil.core.facts import activity_actions, long_task_rows
from veil.tools.recorded_tools import recorded_tool_name
from veil.tools.tool_facts import tool_fact_rows, tool_fact_status
from veil.autonomy import phone_push
from veil.brain.consolidation_state import load_state as dream_state
from veil.brain.content_safety import redact_text
from veil.brain.recent_experiences import last_glance
from veil.brain.memory_tool_protocol import NATIVE_TOOLS
from veil.system.diagnostic_report import (
    AUTONOMY_LOG, CHECKPOINT, CONSOLIDATION_STATE, CONTEXT_LOG,
    MEMORY_DIAGNOSTICS, PROVIDER_LOG, TOOLS_LOG,
    _guard, _json, _now, _parse_time,
    _dir_size as _dir_size, _git_info as _git_info, project_wakes,
    _role_dir, _rows, _text, _time_text, format_report, provider_path as provider_path,
    service_error_path, service_info, trace as trace, valid_id as valid_id,
)

ISSUE_LIMIT = 200
STATE_LABELS = {
    'running': '运行中',
    'observed': '最近有成功记录', 'idle': '空闲/就绪',
    'paused': '已暂停', 'error': '出错',
    'attention': '需要关注', 'unknown': '未知',
}
MODULE_LABELS = {
    'chat': '聊天服务', 'model': '模型接口', 'memory': '记忆',
    'consolidation': '认知巩固', 'brain_health': 'Brain 健康巡检',
    'autonomy': '自主活动', 'glance': '瞄一眼',
    'tools': '工具执行', 'mcp': 'MCP 服务',
    'long_task': '长期任务', 'budget': '后台预算',
}
GROUP_LABELS = {
    'web': '上网', 'github': 'GitHub', 'desktop_control': '操控桌面',
    'memory_admin': '整理记忆',
    'garden_forum': '花园论坛', 'garden_play': '花园游戏', 'garden_games': '花园桌游', 'garden_more': '花园其他',
    'nowhere': '乌有乡', 'social': '社交',
    'other': '未分组的新工具', 'lab': '实验台与工作区文件', 'self': '作息与记录',
}


def _clamp_hours(hours):
    try:
        return max(1, min(int(hours or 72), 24 * 30))
    except (TypeError, ValueError):
        return 72


def config_findings(inventory, chat=None):
    """Report measured overruns and the same readiness check used by model selection."""
    findings = []
    if not isinstance(inventory, dict):
        findings.append({'id': 'budget-unknown', 'level': 'unknown', 'title': '工具清单暂不可用'})
    else:
        for item in inventory.get('over', []):
            group = item.get('group')
            label = GROUP_LABELS.get(group, group) if group else '常驻工具'
            findings.append({
                'id': 'budget-group-' + group if group else 'budget-always-on',
                'level': 'warning', 'title': f'{label}说明超出预算',
                'detail': f"超出预算，实际 {item.get('bytes', '?')} B，上限 {item.get('limit', '?')} B",
                'tools': sorted(row['name'] for row in inventory.get('rows', ()) if row.get('group') == group),
            })

    cfg = getattr(chat, 'cfg', None)
    provider = getattr(cfg, 'provider', None)
    models = getattr(cfg, 'models', None)
    if isinstance(provider, dict):
        if not provider.get('model') or not provider.get('base_url'):
            findings.append({'id': 'model-config-invalid', 'level': 'error', 'title': '模型配置缺少 model 或 base_url'})
        elif models and _guard(lambda: models._key_available(provider)) is False:
            findings.append({'id': 'model-key-missing', 'level': 'error', 'title': '请检查模型密钥或订阅授权'})
    return findings


def _module(module_id, state, evidence, reason='', last_ok=None, last_fail=None):
    return {'id': module_id, 'name': MODULE_LABELS.get(module_id, module_id),
            'state': state, 'state_label': STATE_LABELS.get(state, state),
            'last_ok_at': _time_text(last_ok), 'last_fail_at': _time_text(last_fail),
            'evidence': evidence, 'reason': reason}


def _latest(rows, predicate, key='time'):
    found = None
    for row in rows:
        if not isinstance(row, dict) or not predicate(row):
            continue
        when = _parse_time(row.get(key))
        if when and (found is None or when > found[0]):
            found = (when, row)
    return found


def _brain_health_snapshot(root, role):
    """Strictly read-only reader for latest Brain P5 report, settings and scheduler status."""
    from veil.brain import brain_health
    settings = _guard(lambda: brain_health.load_health_settings(root, role)) or dict(brain_health.DEFAULT_HEALTH_SETTINGS)
    latest = _guard(lambda: brain_health.load_latest_report(root, role))
    scheduler = _guard(lambda: brain_health.load_scheduler_status(root, role))
    return settings, latest, scheduler


def _brain_health_module(snapshot, now):
    from veil.brain.brain_health import health_report_state

    settings, latest, scheduler = snapshot
    state, scanned_at, failed_at, stale = health_report_state(settings, latest, scheduler, now)
    if state == 'paused':
        return _module('brain_health', 'paused', 'health-settings.json 自动巡检已关闭或仅手动',
                       last_ok=scanned_at, last_fail=failed_at)
    if state == 'scheduler_error':
        return _module('brain_health', 'error', 'health-reports/scheduler-status.json 记录了定时巡检失败',
                       reason=redact_text(f"{scheduler.get('error_type')}: {scheduler.get('detail')}")[:120],
                       last_ok=scanned_at, last_fail=failed_at)
    if state == 'missing':
        return _module('brain_health', 'unknown', '尚未运行过 Brain 健康巡检')
    summary = latest.get('summary') or {}
    error = int(summary.get('error_count') or 0) > 0
    status = 'error' if error else 'attention' if state != 'observed' else 'observed'
    reason = ('巡检报告已过期' if stale else '巡检未完成' if state == 'incomplete'
              else _text(summary.get('status_label')))
    return _module('brain_health', status, 'health-reports/latest.json 最近一次巡检报告',
                   reason=reason[:120], last_ok=scanned_at if status == 'observed' else None,
                   last_fail=scanned_at if error else None)


def _diagnostic_history(root, role, *, failures_only=False):
    base = _role_dir(root, role)
    wakes = _rows(base / AUTONOMY_LOG, 200)
    # An ended wake cannot change the overview, even if it sent queued messages.
    ended = [] if failures_only else [r for r in wakes if r.get('result') in ('已结束', '完成')]
    outcomes = ('失败',) if failures_only else ('失败', '部分完成', '搁置', '被打断')
    projected = project_wakes(base, (r for r in wakes if r.get('result') in outcomes))
    return {TOOLS_LOG: _rows(base / TOOLS_LOG), PROVIDER_LOG: _rows(base / PROVIDER_LOG, 400),
            CONTEXT_LOG: _rows(base / CONTEXT_LOG, 400),
            AUTONOMY_LOG: [*ended, *projected], 'glance': last_glance(base),
            CONSOLIDATION_STATE: dream_state(base / CONSOLIDATION_STATE),
            MEMORY_DIAGNOSTICS: _rows(base / MEMORY_DIAGNOSTICS, 300)}


def _budget_state(budget_row, daily, unverified):
    if unverified:
        return _module('budget', 'error', '费用账本存在待核实记录，付费请求已暂停')
    if isinstance(budget_row, tuple) and len(budget_row) == 2:
        spent, pending = budget_row
        return _module('budget', 'running', '来自预算账本的分类合计',
                               reason=f'今天自主活动 ¥{spent}（预留 ¥{pending}）'
                                      + (f' / 上限 ¥{daily}' if daily else ''))
    return _module('budget', 'unknown', '命令行模式：没有预算合计')


def _model_responded(row):
    usage = row.get('usage_status')
    return row.get('sent') and not row.get('error') and (
        usage == 'reported' or (row.get('kind') == 'tool_step_context' and row.get('latency_seconds') is not None
                                and usage not in ('preflight', 'untrusted')))


def _observations(module, rows, good, failed, key='time'):
    """Record the last two facts without treating an unrelated success as recovery."""
    ok, error = _latest(rows, good, key), _latest(rows, failed, key)
    latest_error = error and (not ok or error[0] > ok[0])
    state = 'error' if latest_error else 'observed' if ok else 'unknown'
    reason = ''
    if latest_error:
        row = error[1]
        reason = recorded_tool_name(row) if row.get('tool') else _text(row.get('type') or row.get('result'))
    return _module(module, state, '近期记录' if ok or error else '无近期记录', reason=reason,
                   last_ok=ok and ok[0], last_fail=error and error[0])


def _report_modules(root, role, hub, history, health, now):
    from veil.system.ledger_recovery import is_unverified

    base = _role_dir(root, role)
    chat = getattr(hub, 'chat', None)
    budget = getattr(chat, 'budget', None)
    tools = [row for row, _ in tool_fact_rows(history[TOOLS_LOG])]
    def success(row):
        return tool_fact_status(row) in ('succeeded', 'verified_executed')

    def failure(row):
        return tool_fact_status(row) == 'failed' and row.get('state') in ('出错', '失败', '超时')

    glance = history['glance']
    dream = history[CONSOLIDATION_STATE]
    settings = _json(base / 'cognitive-consolidation.json', None)
    enabled = settings.get('enabled') if isinstance(settings, dict) else None
    dream_result = dream['last_status']
    dream_failed = dream_result in ('error', 'failed')
    dream_status = ('paused' if enabled is False else 'error' if dream_failed else 'observed' if dream_result == 'completed'
                   else 'attention' if dream_result == 'budget_exhausted' else 'unknown')
    modules = [
        _observations('model', [*history[CONTEXT_LOG], *history[PROVIDER_LOG]],
                      _model_responded, lambda r: bool(r.get('type') or r.get('status'))),
        _observations('tools', tools, success, failure),
        _observations('memory', [r for r in tools if recorded_tool_name(r) in NATIVE_TOOLS], success, failure),
        *(_observations(module, rows, lambda r: r.get('result') in ('已结束', '完成'),
                        lambda r: r.get('result') == '失败', 'finished_at')
          for module, rows in (('autonomy', history[AUTONOMY_LOG]), ('glance', [glance]))),
        _brain_health_module(health, now),
        _budget_state(_guard(lambda: budget.category_totals(role)) if budget else None,
                      getattr(budget, 'autonomy_daily', None), is_unverified(root)),
        _module('consolidation', dream_status, '自动整理已关闭' if enabled is False else '整理运行记录',
                reason=redact_text(dream['last_reason'])[:120], last_ok=dream['last_success_at'],
                last_fail=dream['last_run_at'] if dream_failed else None),
    ]
    if document := _json(base / 'long-task.json', None):
        try:
            tasks = long_task_rows(document)
            for task in tasks:
                modules.append(_module('long_task', 'idle' if task['status'] == 'completed' else 'attention',
                                       _text(task['status']), reason=_text(task.get('title'))[:80]))
        except (KeyError, ValueError):
            modules.append(_module('long_task', 'attention', '长期任务记录无法读取'))
    return modules


def _issue(time_value, module, kind, severity, title, detail='', request_id='', run_id='',
           call_id='', extra=None, stable_key=''):
    detail = redact_text(detail)[:1200]
    request_id, run_id, call_id = _text(request_id), _text(run_id), _text(call_id)
    # Untimed connection errors need a stable ID across refreshes.
    parts = (time_value, module, kind, title, request_id, run_id, call_id, detail[:120])
    raw = 'stable|' + _text(stable_key) if stable_key else '|'.join(map(_text, parts))
    row_id = hashlib.sha1(raw.encode('utf-8', 'ignore')).hexdigest()[:12]
    row = {'id': row_id,
           'time': _time_text(time_value), 'module': module,
           'module_label': MODULE_LABELS.get(module, module), 'kind': kind,
           'severity': severity, 'title': title, 'detail': detail,
           'request_id': request_id, 'run_id': run_id,
           'call_id': call_id, 'confirmed': bool(request_id or run_id or call_id), 'recovery': 'unknown'}
    if extra:
        row.update(extra)
    return row


def _recent(rows, cutoff, *keys):
    keys = keys or ('time',)
    for row in rows:
        when = _parse_time(next((row.get(key) for key in keys if row.get(key)), None))
        if when is not None and when >= cutoff:
            yield when, row


def _receipt_key(row):
    key = row.get('request_id'), row.get('call_id'), recorded_tool_name(row)
    return key if all(isinstance(value, str) and value for value in key) else None


def _request_issues(base, history, cutoff, failures_only):
    for when, row in _recent(_rows(base / phone_push.FAILURE_LOG, 200), cutoff):
        reason, kind = row.get('reason'), row.get('kind')
        if isinstance(reason, str) and reason in phone_push.FAILURES:
            label = phone_push.KINDS.get(kind, ('通知',))[0] if isinstance(kind, str) else '通知'
            yield _issue(when, 'notification', 'web_push_failed', 'error', f'网页 {label}推送异常',
                         detail=phone_push.FAILURES[reason], extra={'module_label': '手机通知'})
    for when, row in _recent(history[PROVIDER_LOG], cutoff):
        request_id, run_id = _text(row.get('request_id')), _text(row.get('run_id'))
        status = row.get('status')
        title = ('接口返回 HTTP ' + str(status)) if isinstance(status, int) else _text(row.get('type') or '请求失败')
        if row.get('input_context_limit'):
            title += '（命中模型输入上限）'
        yield _issue(when, 'model', 'model_error', 'error', title, detail=row.get('detail'),
                      request_id=request_id, run_id=run_id,
                      extra={'model': row.get('model'), 'source': _text(row.get('kind')) or 'unknown',
                             'note': '' if (request_id or run_id) else '旧记录没有关联 id，无法确认属于哪一轮'})
    receipts = set()
    for row, orphaned in tool_fact_rows(history[TOOLS_LOG]):
        if key := _receipt_key(row):
            receipts.add(key)
        when = _parse_time(row.get('time'))
        if not when or when < cutoff:
            continue
        status = tool_fact_status(row, orphaned=orphaned)
        if failures_only and status != 'failed':
            continue
        detail = row.get('detail')
        if status in ('unconfirmed', 'in_progress'):
            kind, severity, title = 'unknown_side_effect', 'attention', '执行结果未确认'
        elif status == 'confirmation_required':
            kind, severity, title = 'service_confirmation', 'notice', '服务要求确认'
        elif status == 'failed' and row.get('state') in ('出错', '失败', '超时'):
            kind, severity, title = 'tool_error', 'error', '执行失败'
        elif status == 'rejected':
            kind, severity, title = 'denial', 'notice', '被拒绝'
            detail = detail or '这条记录没有保留拒绝原因。'
        else:
            continue
        yield _issue(when, 'tools', kind, severity, f'{recorded_tool_name(row)} {title}', detail=detail,
                     request_id=row.get('request_id'), run_id=row.get('autonomy_run_id'), call_id=row.get('call_id'),
                     extra={'note': '需要先核对目标，再决定是否重试'} if kind == 'unknown_side_effect' else None)
    if not failures_only:
        checkpoint = _json(base / CHECKPOINT, {})
        evidence = checkpoint.get('evidence') if isinstance(checkpoint, dict) else None
        for when, item in _recent((r for r in evidence or () if isinstance(r, dict)), cutoff):
            # Checkpoints are historical fallback evidence, not a second outcome for a ledger call.
            if (_receipt_key(item) in receipts or item.get('read_only') is True
                    or tool_fact_status(item) != 'unconfirmed'):
                continue
            yield _issue(when, 'tools', 'unknown_side_effect', 'attention', f"{recorded_tool_name(item)} 的结果没有确认",
                         detail='副作用可能已经发生；程序已阻止自动重试。',
                         request_id=item.get('request_id'), call_id=item.get('call_id'),
                         extra={'note': '需要先核对目标，再决定是否重试'})
    for when, row in _recent(history[AUTONOMY_LOG], cutoff, 'finished_at', 'started_at'):
        result = row.get('result')
        if result != '失败' and (failures_only or result not in ('部分完成', '搁置', '被打断')):
            continue
        severity = 'error' if result == '失败' else ('notice' if result == '部分完成' else 'info')
        yield _issue(when, 'autonomy', 'autonomy_' + _text(result), severity, f'自主活动{result}',
                     detail=row.get('result_reason'), run_id=_text(row.get('started_at')),
                     extra={'tools': activity_actions(row)})
    glance = history['glance']
    if glance and glance.get('result') == '失败':
        for when, row in _recent([glance], cutoff, 'finished_at'):
            yield _issue(when, 'glance', 'glance_failed', 'error', '瞄一眼失败', detail=row.get('result_reason'),
                         run_id='glance:' + row['started_at'])


def _confirmed_writes(base, operations):
    from contextlib import closing

    from veil.brain.storage.brain_read import connect_readonly
    with closing(connect_readonly(base / 'brain.db', timeout=0.2)) as db:
        rows = db.execute("SELECT json_extract(detail_json,'$.operation_id') AS op FROM write_journal "
                          "WHERE operation!='legacy_claim' AND op IN (SELECT value FROM json_each(?))",
                          (json.dumps(list(operations)),))
        return {row[0] for row in rows}


def _memory_issues(base, history, cutoff, health):
    recent = list(_recent(history[MEMORY_DIAGNOSTICS], cutoff))
    operations = {r['operation_id'] for _, r in recent if isinstance(r.get('operation_id'), str)}
    confirmed = (_guard(lambda: _confirmed_writes(base, operations)) or set()) if operations else set()
    for when, row in recent:
        code = _text(row.get('code'))
        if code == 'retrieval_failed':
            yield _issue(when, 'memory', 'memory_retrieval', 'error',
                          f"记忆检索在 {row.get('stage')} 阶段失败", detail=row.get('error_type'))
        elif code == 'memory_tool_failed':
            tool, detail = recorded_tool_name(row), _text(row.get('error_type'))
            recovered = isinstance(row.get('operation_id'), str) and row['operation_id'] in confirmed
            if tool in ('hold', 'trace_mem'):
                detail += ' · ' + ('写入已核实' if recovered else '未写入' if row.get('not_sent') is True else '写入结果未确认，请先核对')
            yield _issue(when, 'memory', 'memory_tool', 'error', f"记忆工具 {tool} 失败", detail=detail,
                         extra={'recovery': 'confirmed' if recovered else 'unknown'})
        elif code == 'provider_input_context_limit':
            yield _issue(when, 'memory', 'memory_limit', 'notice',
                          '模型输入超过上限（记忆侧记录）', detail=row.get('model'))
    cons_eff = history[CONSOLIDATION_STATE]
    if cons_eff['last_status'] in ('error', 'failed'):
        when = _parse_time(cons_eff.get('last_run_at'))
        if when and when >= cutoff:
            yield _issue(when, 'consolidation', 'consolidation_error', 'error', '后台认知巩固运行失败',
                          detail=cons_eff['last_reason'] or cons_eff['last_status'], run_id=cons_eff['last_run_id'])
    sched = (health[2] if health is not None else _json(base / 'health-reports/scheduler-status.json', {})) or {}
    if isinstance(sched, dict) and sched.get('status') == 'error':
        when = _parse_time(sched.get('time'))
        if when and when >= cutoff:
            yield _issue(when, 'brain_health', 'health_scheduler_error', 'error', 'Brain 健康定时巡检异常',
                          detail=f"{sched.get('error_type') or 'Error'}: {_text(sched.get('detail'))}")


def _runtime_issues(root, cutoff):
    path = service_error_path(root)
    when = _guard(lambda: datetime.fromtimestamp(path.stat().st_mtime).astimezone())
    if not when or when < cutoff:
        return
    crash = _guard(lambda: path.read_text(encoding='utf-8').strip())
    if crash:
        tail = _guard(lambda: (Path(root) / 'web_service_traceback.txt').read_text(encoding='utf-8').strip())
        detail = f'{crash[:300]}\n{tail[-600:]}' if tail else crash[:500]
        note = '已保留脱敏 traceback 末尾栈帧（web_service_traceback.txt）' if tail else '只有一行摘要；完整 traceback 没有保存'
        yield _issue(when, 'chat', 'crash', 'error', '服务上一次异常退出', detail=detail, extra={'note': note})


def _connection_issues(mcp_errors, mcp_error_times, cutoff, now):
    if not isinstance(mcp_errors, dict):
        return
    error_times = mcp_error_times if isinstance(mcp_error_times, dict) else {}
    for service_id, message in mcp_errors.items():
        raw_time = error_times.get(service_id)
        parsed_time = _parse_time(raw_time) if raw_time else None
        if parsed_time is not None and parsed_time < cutoff:
            continue
        extra_fields = {'note': '只在本次运行内有效，重启后这条就没有了'}
        if parsed_time is None:
            extra_fields['observed_at'] = now.isoformat(timespec='seconds')
        yield _issue(parsed_time or '', 'mcp', 'mcp_error', 'error', f'MCP 服务 {service_id} 出错',
                      detail=message,
                      stable_key=f'mcp|{service_id}|{_text(message)}', extra=extra_fields)


def _mark_recovered(rows, contexts):
    # A later successful response must belong to the same request.
    failed_ids = {r['request_id'] for r in rows if r['module'] == 'model' and r.get('request_id')}
    if not failed_ids:
        return
    successes = {}
    for call in contexts:
        rid = _text(call.get('request_id'))
        if rid in failed_ids and _model_responded(call):
            when = _parse_time(call.get('time'))
            if when and (rid not in successes or when > successes[rid]):
                successes[rid] = when
    for row in rows:
        success = successes.get(row.get('request_id'))
        if success and row['module'] == 'model' and (failed := _parse_time(row.get('time'))) and success > failed:
            row['recovery'] = 'confirmed'


def recent_issues(root, role, hours=72, mcp_errors=None, mcp_error_times=None, limit=ISSUE_LIMIT,
                  *, history=None, health=None, now=None, hub=None, failures_only=False):
    now = now or _now()
    history = _diagnostic_history(root, role, failures_only=failures_only) if history is None else history
    if hub is not None:
        mcp = getattr(getattr(hub, 'chat', None), 'mcp_services', None)
        mcp_errors = dict(getattr(mcp, 'errors', {}) or {})
        mcp_error_times = dict(getattr(mcp, 'error_times', {}) or {})
    cutoff = now - timedelta(hours=_clamp_hours(hours))
    base = _role_dir(root, role)
    issues = [
        *_request_issues(base, history, cutoff, failures_only),
        *_memory_issues(base, history, cutoff, health),
        *_runtime_issues(root, cutoff),
        *_connection_issues(mcp_errors, mcp_error_times, cutoff, now),
    ]
    if failures_only:
        issues = [row for row in issues if row['severity'] == 'error']
    issues.sort(key=lambda row: row.get('time') or row.get('observed_at') or '', reverse=True)
    rows = issues[:limit]
    _mark_recovered(rows, history[CONTEXT_LOG])
    return rows


def overview(root, role, hub=None, hours=72, *, issue_limit=60, failures_only=False):
    now = _now()
    hours = _clamp_hours(hours)
    history = _diagnostic_history(root, role, failures_only=failures_only)
    health = None if failures_only else _brain_health_snapshot(root, role)
    issues = recent_issues(root, role, hours=hours, history=history, health=health, hub=hub,
                           now=now, failures_only=failures_only)
    result = {'generated_at': now.isoformat(timespec='seconds'), 'character': role, 'hours': hours,
              'service': service_info(root, role, hub, details=not failures_only),
              'issues': issues[:issue_limit], 'counts': {'issues': len(issues)}}
    if not failures_only:
        chat = getattr(hub, 'chat', None)
        result['modules'] = _report_modules(root, role, hub, history, health, now)
        result['config'] = config_findings(getattr(chat, 'tool_inventory_snapshot', None), chat=chat) if chat else []
    return result


def report_text(root, role, hub=None, hours=72, issue_id='', *, failures_only=False):
    """Plain text for the clipboard: no chat text, no memory text, no API key."""
    now = _now()
    if issue_id:
        data = {'issues': recent_issues(root, role, hours=hours, now=now, hub=hub,
                                        failures_only=failures_only)}
    else:
        data = overview(root, role, hub=hub, hours=hours, issue_limit=ISSUE_LIMIT, failures_only=failures_only)
    return format_report(data, now, online=hub is not None, hours=hours, issue_id=issue_id)


def main(argv=None):
    parser = argparse.ArgumentParser(description='VEIL 诊断报告（只读，可在服务停止后运行）')
    parser.add_argument('--data-root', default='data')
    parser.add_argument('--role', default='peter')
    parser.add_argument('--hours', type=int, default=72)
    parser.add_argument('--issue', default='', help='只输出这一条问题的详情')
    parser.add_argument('--json', action='store_true', help='输出 JSON 而不是文本')
    args = parser.parse_args(argv)
    if args.json:
        data = overview(args.data_root, args.role, hours=args.hours, issue_limit=ISSUE_LIMIT)
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return 0
    print(report_text(args.data_root, args.role, hours=args.hours, issue_id=args.issue))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
