"""P5: Strictly read-only Brain health inspection, periodic scheduling, and sanitized reporting.

Never deletes, merges, archives, or mutates memories, events, versions, or tombstones in brain.db.
Opens brain.db strictly with ?mode=ro URI and enforces bounded sampling and execution time.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from veil.brain.health_checks import (
    _ScanTimeout, _check, _check_distribution, _check_duplicates, _check_events,
    _check_integrity, _check_memory_links, _check_retrieval_index,
    _deadline_reached, _exact_duplicate_groups, _guard, _memory_vector_issues,
)
from veil.brain.storage.brain_read import (
    RAW_MARKDOWN_SQL, connect_readonly as _ro_connect,
    continuation_targets,
)
from veil.brain.storage.primitives import load_json_dict as _read_json_dict, record_wall_time as _parse_dt
from veil.core.facts import reportable_cache_tokens
from veil.paths import atomic_write_bytes
from veil.system.diagnostic_report import _parse_time, read_observations

DEFAULT_HEALTH_SETTINGS = {'enabled': True, 'schedule': 'daily_night', 'idle_only': True}
VALID_SCHEDULES = ('daily_night', 'every_6h', 'manual_only')
ALL_CHECK_IDS = ('H-1', 'H-2', 'H-3', 'H-4', 'H-5', 'H-6', 'H-7', 'H-8', 'H-9')
DEFAULT_NIGHT_WINDOW = ((1, 0), (6, 0))
EVENT_ROW_LIMIT = 20000
_SCAN_LOCK, _SETTINGS_LOCK = threading.Lock(), threading.Lock()
_LOGGER = logging.getLogger(__name__)
_PROCESS_STARTED_AT = datetime.now().astimezone().isoformat(timespec='seconds')
_SCOPE_LABELS = {
    'current': '全库当前', 'current+range': '全库当前 + 指定期间',
    'range': '指定期间', 'range (all logs)': '日志当前窗口',
    'current+retained-history': '当前进程 + 历史日志窗口',
}
_EXP_FAILURE_GROUPS = {
    'request_failed': 'request', 'cut_off': 'cut_off', 'unreadable': 'format',
    'unfixed_draft': 'quality', 'fact_mismatch': 'fact',
}
_DELTA_KEYS = ('active_memories', 'events_total', 'warn_count', 'error_count')


def _loaded_code_version():
    try:
        root = Path(__file__).resolve().parents[2]
        if (root / '.git').exists():
            res = subprocess.run(['git', '-C', str(root), 'rev-parse', '--short', 'HEAD'],
                                 capture_output=True, text=True, timeout=2)
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
    except Exception:
        pass
    return 'unknown'


_LOADED_CODE_VERSION = _loaded_code_version()


def runtime_identity():
    return {'code_version': _LOADED_CODE_VERSION, 'process_started_at': _PROCESS_STARTED_AT}


def _in_range(value, dt_from, dt_to):
    if dt_from is None and dt_to is None:
        return True
    parsed = _parse_dt(value)
    return parsed is not None and (dt_from is None or parsed >= dt_from) and (dt_to is None or parsed < dt_to)


def _range_bounds(from_date='', to_date=''):
    dt_from = datetime.strptime(from_date.strip()[:10], '%Y-%m-%d') if isinstance(from_date, str) and from_date.strip() else None
    dt_to = (datetime.strptime(to_date.strip()[:10], '%Y-%m-%d') + timedelta(days=1)) if isinstance(to_date, str) and to_date.strip() else None
    return dt_from, dt_to


def _role_dir(data_root, role_id):
    return Path(data_root) / str(role_id)


def health_reports_dir(root, role_id):
    return _role_dir(root, role_id) / 'health-reports'


def scheduler_status_path(root, role_id):
    return health_reports_dir(root, role_id) / 'scheduler-status.json'


def _write_json(path, payload, *, indent=2):
    atomic_write_bytes(Path(path), json.dumps(payload, ensure_ascii=False, indent=indent).encode('utf-8'), sync_parent=False)


def load_scheduler_status(root, role_id):
    return _read_json_dict(scheduler_status_path(root, role_id))


def _save_scheduler_status(root, role_id, payload):
    try:
        _write_json(scheduler_status_path(root, role_id), payload)
    except OSError:
        pass


def load_health_settings(root, role_id):
    data = _read_json_dict(_role_dir(root, role_id) / 'health-settings.json')
    if data is None:
        return dict(DEFAULT_HEALTH_SETTINGS)
    return {
        'enabled': bool(data.get('enabled', DEFAULT_HEALTH_SETTINGS['enabled'])),
        'schedule': data['schedule'] if data.get('schedule') in VALID_SCHEDULES else DEFAULT_HEALTH_SETTINGS['schedule'],
        'idle_only': bool(data.get('idle_only', DEFAULT_HEALTH_SETTINGS['idle_only'])),
    }


def save_health_settings(root, role_id, payload):
    if not isinstance(payload, dict):
        raise ValueError('无效的健康检查配置。')
    with _SETTINGS_LOCK:
        current = load_health_settings(root, role_id)
        for key in ('enabled', 'idle_only'):
            if key in payload:
                if type(payload[key]) is not bool:
                    raise ValueError(f'{key} 必须是布尔值。')
                current[key] = payload[key]
        if 'schedule' in payload:
            if payload['schedule'] not in VALID_SCHEDULES:
                raise ValueError('无效的检查周期。')
            current['schedule'] = payload['schedule']
        _write_json(_role_dir(root, role_id) / 'health-settings.json', current)
        return current


def period_state(period):
    if not period or not period.get('requested'):
        return 'not_requested'
    if period.get('status') in ('incomplete', 'unavailable'):
        return 'incomplete'
    history = period.get('historical_state') or {}
    if not history.get('available'):
        return 'no_snapshot'
    return 'single_snapshot' if history.get('delta_known') is False else 'delta'


def load_latest_report(root, role_id, from_date='', to_date=''):
    if from_date or to_date:
        _range_bounds(from_date, to_date)
    return _read_json_dict(health_reports_dir(root, role_id) / 'latest.json')


def health_report_state(settings, report, scheduler, now):
    """Classify the same persisted report for Diagnostics and maintenance notices."""
    scanned_at = _parse_time((report or {}).get('scanned_at'))
    scheduler = scheduler or {}
    failed_at = _parse_time(scheduler.get('time')) if scheduler.get('status') == 'error' else None
    max_age = timedelta(hours=6 if settings['schedule'] == 'every_6h' else 24, minutes=10)
    stale = scanned_at is None or now - scanned_at > max_age
    summary = (report or {}).get('summary') or {}
    if not settings['enabled'] or settings['schedule'] == 'manual_only':
        state = 'paused'
    elif scheduler.get('status') == 'error' and (scanned_at is None or (failed_at is not None and failed_at >= scanned_at)):
        state = 'scheduler_error'
    elif not report:
        state = 'missing'
    elif report.get('incomplete'):
        state = 'incomplete'
    elif int(summary.get('error_count') or 0):
        state = 'findings'
    elif int(summary.get('warn_count') or 0):
        state = 'warning'
    else:
        state = 'stale' if stale else 'observed'
    return state, scanned_at, failed_at, stale


def _save_report(root, role_id, report):
    """Persist the snapshot first, then latest.json so partial saves never look complete."""
    rdir = health_reports_dir(root, role_id)
    rdir.mkdir(parents=True, exist_ok=True)
    stats, summary = report.get('stats', {}), report.get('summary', {})
    snap = {
        'day': time.strftime('%Y-%m-%d'), 'scanned_at': report.get('scanned_at'),
        'active_memories': stats.get('active_memories', 0), 'events_total': stats.get('events_total', 0),
        'warn_count': summary.get('warn_count', 0), 'error_count': summary.get('error_count', 0),
        'incomplete': bool(report.get('incomplete')),
    }
    with (rdir / 'health-snapshots.jsonl').open('a', encoding='utf-8') as fh:
        fh.write(json.dumps(snap, ensure_ascii=False) + '\n')
        fh.flush()
        os.fsync(fh.fileno())
    _write_json(rdir / 'latest.json', report)


def _scan_dated_changes(conn, tables, checks, period, dt_from, dt_to, deadline, *, mem_rows,
                        event_rows, event_total, events_sampled, stage_total, version_total,
                        dangling_evidences, ev_link_issues, vec_by_id, vector_identity, vector_issues):
    _guard(deadline)
    created_in_range = [r for r in mem_rows if _in_range(r['created'], dt_from, dt_to)]
    period_mems = [r for r in created_in_range if not r['is_tombstone'] and not r['is_deleted']]
    period_ids = {r['id'] for r in period_mems}
    ev_time = lambda ev: (ev['created_at'] or ev['first_at']) if 'created_at' in ev.keys() else ev['first_at']
    period_events = [ev for ev in event_rows if _in_range(ev_time(ev), dt_from, dt_to)]
    period_event_ids = {ev['event_id'] for ev in period_events}
    stage_times = conn.execute('SELECT at FROM event_stages LIMIT 20000').fetchall() if 'event_stages' in tables else []
    version_times = conn.execute('SELECT time FROM versions ORDER BY seq DESC LIMIT 20000').fetchall() if 'versions' in tables else []

    p_dups = list(_exact_duplicate_groups(period_mems))
    event_links = [ev for ev in ev_link_issues if ev.get('eventId') in period_event_ids]
    p_dangling = [ev for ev in dangling_evidences if ev.get('memId') in period_ids] + event_links
    p_index = [
        issue for row in period_mems
        for issue in (vector_issues[row['id']] if row['id'] in vector_issues
                      else _memory_vector_issues(row, vec_by_id.get(row['id']), vector_identity))
    ]
    growth = {
        'memories_created': len(created_in_range), 'events_created': len(period_events),
        'event_stages': sum(_in_range(r['at'], dt_from, dt_to) for r in stage_times),
        'versions': sum(_in_range(r['time'], dt_from, dt_to) for r in version_times),
        'event_stages_total': stage_total, 'versions_total': version_total,
    }
    coverage = {
        'memory_created_missing': sum(1 for r in mem_rows if not r['is_tombstone'] and not r['is_deleted'] and _parse_dt(r['created']) is None),
        'event_time_missing_in_sample': sum(_parse_dt(ev['first_at'] or ev_time(ev)) is None for ev in event_rows),
        'events_checked': len(event_rows), 'events_total': event_total, 'events_sampled': events_sampled,
        'event_stages_checked': len(stage_times), 'event_stages_total': stage_total,
        'versions_checked': len(version_times), 'versions_total': version_total,
        'time_basis': 'memories.created / events.created_at|first_at / event_stages.at / versions.time',
    }
    if events_sampled or len(stage_times) < stage_total or len(version_times) < version_total:
        coverage.update(partial=True, note='事件/阶段/版本超过单次取样上限，期间计数只覆盖已读取部分；未读取部分没有被当成“不存在”。')
    period.update({
        'status': 'available', 'growth': growth, 'coverage': coverage,
        'duplicates': {'count': len(p_dups), 'evidences': [{'label': ' / '.join(ids), 'note': '期间创建的记忆正文完全一致或规范化相同'} for ids in p_dups[:10]]},
        'dangling': {'count': len(p_dangling), 'evidences': p_dangling[:10]},
        'index_anomalies': {'count': len(p_index), 'evidences': p_index[:10]},
    })
    check_period = {
        'H-1': {k: growth[k] for k in ('memories_created', 'events_created', 'event_stages', 'versions')},
        'H-2': {'duplicate_groups': len(p_dups)}, 'H-3': {'dangling': len(p_dangling)},
        'H-4': {'dangling': len(event_links)}, 'H-7': {'index_anomalies': len(p_index)},
    }
    for check in checks:
        if check['id'] in check_period:
            check.update(period=check_period[check['id']], scope='current+range')


def _recovery_counts(recovery):
    return {k.replace('-', '_'): int(recovery.get(k) or 0) for k in
            ('pending', 'needs-review', 'needs-source', 'recovered', 'covered', 'historical', 'archived')}


def _scan_runtime_logs(checks, rdir, deadline, *, range_requested, from_date, to_date, dt_from, dt_to):
    logs = {'recall-diagnostics.jsonl': 600, 'context-log.jsonl': 600,
            'experience-memory-failures.jsonl': 200, 'peter-page-errors.jsonl': 200}
    obj = ' / '.join(logs)
    window = (lambda row: _in_range(row.get('time'), dt_from, dt_to)) if range_requested else None
    failed_logs, samples = [], []
    for name, limit in logs.items():
        rows, failed = read_observations(rdir / name, None if range_requested else limit, window, deadline)
        if failed:
            failed_logs.append(name)
        samples.append(rows)
    recall_rows, context_rows, exp_fail_rows, page_err_rows = samples
    period = {'from_date': from_date, 'to_date': to_date} if range_requested else None
    if failed_logs:
        timed_out = _deadline_reached(deadline)
        _check(checks, 'H-8', '运行期召回、整理与注入异常统计', 'warn', '诊断日志读取失败，H-8 不可用',
               '无法完整读取 ' + '、'.join(failed_logs) + '；本次不汇报请求、缓存与 P7 注入数量，'
               '避免把读取失败当成零活动。请检查文件权限、占用或稍后重试。'
               + ('（日志扫描已到执行时限）' if timed_out else ''),
               obj=obj, basis=f"时间窗 [{from_date or '全部'}, {to_date or '今天'}] 日志统计",
               source='role runtime jsonl', confidence='不可用（日志读取失败，未汇总为零）',
               scope='range' if range_requested else 'range (all logs)', period=period, complete=False)
        return timed_out

    sent_context = [r for r in context_rows if r.get('sent') is True]
    cache_rows = [(r['actual_input_tokens'], c) for r in sent_context
                  if (c := reportable_cache_tokens(r.get('cached_tokens'), r.get('actual_input_tokens'), r.get('usage_status'))) is not None]
    actual_input, cached_input = sum(p for p, _ in cache_rows), sum(c for _, c in cache_rows)
    omitted_by_req = {}
    for row in sent_context:
        rid = str(row.get('request_id') or '')
        omitted_by_req[rid] = max(omitted_by_req.get(rid, 0), int(row.get('empty_memory_notices_omitted') or 0))

    retention = {}
    for name, rows, limit in (('recall', recall_rows, 240), ('experience', exp_fail_rows, 20), ('context', context_rows, 600)):
        times = [str(r['time']) for r in rows if r.get('time')]
        retention[name] = {'rows': len(rows), 'limit': limit, 'truncated': len(rows) >= limit,
                           'from': min(times, default=''), 'to': max(times, default='')}
    window_from = from_date or retention['recall']['from']
    window_to = to_date or retention['recall']['to']
    process_started = _parse_dt(_PROCESS_STARTED_AT)

    judge_groups, degraded_groups, exp_groups = Counter(), Counter(), Counter()
    degraded_overlap = budget_drop_count = 0
    warnings = list(page_err_rows)
    for row in recall_rows:
        judge = row.get('judge')
        failed = isinstance(judge, dict) and judge.get('status') == 'failed'
        if failed:
            reason = str(judge.get('reason') or 'unattributed')
            judge_groups[f"timeout:{judge.get('detail') or 'unknown'}" if reason == 'timeout' else reason] += 1
        retrieval = row.get('retrieval') if isinstance(row.get('retrieval'), dict) else {}
        fallback = retrieval.get('degraded') or retrieval.get('fallback')
        degraded = row.get('degraded') or fallback
        if isinstance(degraded, dict):
            degraded_groups[f"{degraded.get('stage') or '?'}:{degraded.get('reason') or '?'}:{degraded.get('detail') or ''}"] += 1
        elif degraded:
            degraded_groups[f'retrieval:{degraded}'] += 1
        explicit = isinstance(row.get('degraded'), dict)
        degraded_overlap += failed and explicit
        budget_drop_count += bool(row.get('budget_dropped'))
        if failed or explicit or fallback or row.get('failure') or row.get('budget_dropped'):
            warnings.append(row)

    for row in exp_fail_rows:
        cat = _EXP_FAILURE_GROUPS.get(str(row.get('what') or 'unknown'), str(row.get('what') or 'unknown'))
        exp_groups[cat] += 1
        if cat in ('request', 'cut_off', 'format'):
            warnings.append(row)

    retained_warns = len(warnings)
    runtime_warns = retained_warns if range_requested else sum(
        1 for r in warnings if process_started and (when := _parse_dt(r.get('time'))) and when >= process_started)
    judge_fail_count, degraded_count = sum(judge_groups.values()), sum(degraded_groups.values())
    attrib = judge_fail_count - judge_groups.get('unattributed', 0)
    impact = (
        ('' if range_requested else f"当前进程（{_PROCESS_STARTED_AT} 起）运行降级/异常 {runtime_warns} 次；")
        + f"窗口内检索样本 {len(recall_rows)} 轮：检索降级 {degraded_count} 次"
        + f"（其中判官失败 {degraded_overlap} 次，已包含在判官失败中），"
        + f"判官失败 {judge_fail_count} 次（可归因 {attrib}，原因不可考 {judge_groups.get('unattributed', 0)}），"
        + f"预算裁剪 {budget_drop_count} 次，经历整理窗口失败 {len(exp_fail_rows)} 次"
        + f"（请求 {exp_groups['request']} / 截断 {exp_groups['cut_off']} / 格式 {exp_groups['format']} / "
        + f"质量 {exp_groups['quality']} / 事实 {exp_groups['fact']}）；"
        + f"认知页写入错误 {len(page_err_rows)} 次；当前恢复待办见 H-9。"
        + f"统计窗口 {window_from or '未知'}..{window_to or '未知'}（检索日志保留 {retention['recall']['rows']}/"
        + f"上限 {retention['recall']['limit']} 行，失败日志保留 {retention['experience']['rows']}/上限 {retention['experience']['limit']} 行；"
        + f"窗口外不可见，不代表零）。实际发送 {len(sent_context)} 次；缓存用量已报告 {len(cache_rows)} 次"
        + (f"（{cached_input}/{actual_input} tokens）" if actual_input else '')
        + f"；后续工具请求省略空记忆提示 {sum(omitted_by_req.values())} 块。"
    )
    evidences = [
        {'label': f"判官失败 · {'原因不可考（旧 schema）' if g == 'unattributed' else g}",
         'note': f'{c} 次', 'group': g, 'basis': 'recall-diagnostics.jsonl judge.reason/detail'}
        for g, c in judge_groups.most_common(5)
    ] + [
        {'label': f'召回降级 · {g}', 'note': f'{c} 次', 'basis': 'recall-diagnostics.jsonl degraded'}
        for g, c in degraded_groups.most_common(3)
    ]
    _check(checks, 'H-8', '运行期召回、整理与注入异常统计', 'warn' if runtime_warns else 'good',
           (f"{runtime_warns} 次运行降级/异常" if runtime_warns else
            ('运行平稳' if range_requested or not retained_warns else f"当前运行平稳（历史窗口 {retained_warns} 次）")),
           impact, obj=obj, basis=f"统计窗口 {window_from or '全部'}..{window_to or '最新'}；日志保留窗口，不是完整生命周期",
           source='role runtime jsonl + experience ledger',
           confidence='高可信（真实日志计数；旧 schema 无原因的行单独标为不可考）',
           evidences=evidences, scope='range' if range_requested else 'current+retained-history',
           runtime=runtime_identity(), retention=retention, period=period,
           window={'from': window_from, 'to': window_to, 'recall_rows': len(recall_rows), 'experience_rows': len(exp_fail_rows)},
           breakdown={'judge': dict(judge_groups), 'degraded': dict(degraded_groups), 'experience': dict(exp_groups)})
    return False


def _check_background_maintenance(checks, experience_status, judge_status):
    exp = experience_status or {}
    last, recovery = exp.get('last') or {}, exp.get('recovery') or {}
    counts = _recovery_counts(recovery)
    backlog = counts['pending'] + counts['needs_review'] + counts['needs_source']
    from veil.brain.recent_experiences import experience_health
    problem = {'error': '最近一次整理失败', 'stalled': '经历整理后台停滞'}.get(experience_health(exp))
    judge_breaker = bool((judge_status or {}).get('breaker_open'))
    labels = [label for active, label in ((judge_breaker, '判官已熔断'), (problem, problem), (backlog, f'待处理 {backlog} 条')) if active]
    last_text = ('无' if not last else
                 f"{last.get('kind') or '?'} @ {last.get('time') or '?'}，"
                 f"写入 {last.get('written', 0)}、更新 {last.get('updated', 0)}、未修复 {last.get('unfixed', 0)}、"
                 f"拒绝 {last.get('rejected', 0)}、延后 {last.get('deferred', 0)}"
                 + (f"，{last.get('detail')}" if last.get('detail') else ''))
    identity = runtime_identity()
    impact = (
        f"自动经历整理：{'已开启' if exp.get('enabled') else '已关闭'}（可用={bool(exp.get('available'))}）；"
        f"判官熔断：{'已熔断' if judge_breaker else '未熔断'}。最近一次整理：{last_text}。"
        f"当前待处理 {backlog} 条（待自动 {counts['pending']} / 待人工 {counts['needs_review']} / 待补来源 {counts['needs_source']}），"
        f"已恢复 {counts['recovered']}，已覆盖 {counts['covered']}，历史关闭 {counts['historical']}；已归档 {counts['archived']}；"
        f"失败日志保留 {int(exp.get('failures_kept') or 0)} 行（上限 20，其中草稿 {int(exp.get('drafts_kept') or 0)} 条），不是完整生命周期。"
        f"运行代码 {identity['code_version']}，进程启动 {identity['process_started_at']}。"
    )
    evidences = [
        {'label': f"{it.get('kind')} · {it.get('status')}",
         'note': f"{it.get('title') or it.get('memory_id') or it.get('ref')} · {it.get('time')}",
         'basis': 'experience-memory.jsonl recovery-state'}
        for it in (recovery.get('items') or [])[:6] if it.get('status') not in ('recovered', 'covered', 'historical', 'archived')
    ]
    _check(checks, 'H-9', '后台整理与写入保护机制状态', 'warn' if (judge_breaker or problem or backlog > 0) else 'good',
           ' · '.join(labels) if labels else '护栏正常', impact,
           obj='brain-write-freeze / ExperienceMemory recovery ledger / RecallJudge',
           basis='直接读取运行组件 status()、recovery-state 账本与锁标志文件', source='live runtime components',
           confidence='高可信（实时状态读数；失败日志只作保留窗口证据）',
           evidences=evidences, scope='current', runtime=identity, recovery=counts)


def _scan_historical_snapshots(root, role_id, rdir, period, dt_from, dt_to, timed_out):
    snapshot_rows, snap_failed = read_observations(
        health_reports_dir(root, role_id) / 'health-snapshots.jsonl',
        predicate=lambda row: _in_range(row.get('scanned_at') or row.get('day'), dt_from, dt_to))
    learned_count, learned_failed = None, False
    try:
        learned_db = rdir / 'learned-context.sqlite3'
        if learned_db.stat().st_size > 0:
            with closing(_ro_connect(learned_db)) as db:
                learned_count = sum(_in_range(json.loads(r[0]).get('time'), dt_from, dt_to)
                                    for r in db.execute('SELECT change FROM revisions WHERE change IS NOT NULL'))
    except FileNotFoundError:
        pass
    except (sqlite3.Error, ValueError, TypeError, OSError):
        learned_count, learned_failed = 0, True
    if learned_count is None:
        learned_rows, learned_failed = read_observations(
            rdir / 'learned-context.versions.jsonl', predicate=lambda row: _in_range(row.get('time'), dt_from, dt_to))
        learned_count = len(learned_rows)
    period['growth']['learned_context_changes'] = learned_count
    if snap_failed or learned_failed:
        period['coverage'].update(history_read_failed=True, note='历史快照或认知版本文件读不完整，期间覆盖不能当成完整。')

    complete = [r for r in snapshot_rows if not r.get('incomplete')]
    if complete:
        first_snap, last_snap, multiple = complete[0], complete[-1], len(complete) >= 2
        state = {
            'available': True, 'delta_known': multiple, 'observations': len(complete),
            'incomplete_snapshots_ignored': len(snapshot_rows) - len(complete),
            'basis': 'health-snapshots.jsonl' + ('（每日只读快照，不含未完成扫描）' if multiple else ''),
            **{k: {'at': s.get('scanned_at') or s.get('day'), 'active_memories': s.get('active_memories'), 'events_total': s.get('events_total')}
               for k, s in (('first', first_snap), ('last', last_snap))},
        }
        if multiple:
            delta = {}
            for k in _DELTA_KEYS:
                try:
                    delta[k] = int(last_snap.get(k) or 0) - int(first_snap.get(k) or 0)
                except (TypeError, ValueError):
                    delta[k] = None
            state.update(delta=delta, limit='快照只记录当日总量与告警数，不能还原期间内部健康状态；期间内部状态只能依据库内时间字段判断。')
            first_at = _parse_dt(first_snap.get('scanned_at') or first_snap.get('day'))
            if dt_from is not None and (first_at is None or first_at.date() > dt_from.date()):
                state.update(coverage='partial', reason='range_starts_before_first_snapshot')
        else:
            state.update(delta=dict.fromkeys(_DELTA_KEYS, None), reason='single_complete_snapshot',
                         limit='只有一条完整快照，没有第二个观测值，变化未知，不能写成 0。')
        period['historical_state'] = state
    else:
        period['historical_state'] = {
            'available': False, 'delta_known': False,
            'reason': 'history_unreadable' if snap_failed else ('only_incomplete_snapshots' if snapshot_rows else 'no_snapshot_in_range'),
            'note': '该时间段没有可用的完整巡检快照；仅能依据 memories.created / events / versions 等带时间字段的库内记录判断“期间变化”，不能虚构当时整体健康状态。',
        }
    if timed_out:
        period.update(status='incomplete', reason='scan_timeout_before_period_complete')


def _read_health_memory_rows(conn, deadline):
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    _guard(deadline)
    mem_rows = conn.execute(
        'SELECT id, title, name, created, bucket, pinned, vector_state, is_tombstone, is_deleted, body, body_sha256, '
        f'instr(({RAW_MARKDOWN_SQL}), char(13) || char(10)) AS has_crlf FROM memories'
    ).fetchall() if 'memories' in tables else []
    _guard(deadline)
    sidecar_rows = []
    if 'sidecar_state' in tables:
        cols = {r[1] for r in conn.execute('PRAGMA table_info(sidecar_state)')}
        sources = ', sources_json' if 'sources_json' in cols else ''
        links = continuation_targets(conn, has_meta='meta' in tables)
        sidecar_rows = conn.execute(f'SELECT memory_id,{links} AS links_json{sources},merged_into FROM sidecar_state s').fetchall()
    return tables, mem_rows, sidecar_rows


def run_health_scan(root, role_id, db_path, *, from_date='', to_date='',
                    experience_status=None, judge_status=None, timeout_s=5.0,
                    configured_embedding_model='', persist=True):
    """Execute deterministic, strictly read-only P5 inspection against brain.db and logs."""
    if not _SCAN_LOCK.acquire(blocking=False):
        raise RuntimeError('health_scan_in_progress')
    try:
        started, timeout_s = time.monotonic(), max(1.0, float(timeout_s))
        deadline = started + timeout_s
        dt_from, dt_to = _range_bounds(from_date, to_date)
        range_requested = bool(dt_from or dt_to)
        scope = {'current_state': True, 'requested_range': range_requested, 'from_date': from_date,
                 'to_date': to_date, 'label': '全库当前 + 指定期间' if range_requested else '全库当前'}
        period = {
            'requested': range_requested, 'from_date': from_date, 'to_date': to_date,
            'status': 'unavailable' if range_requested else 'not_requested', 'growth': {},
            **{k: {'count': 0, 'evidences': []} for k in ('duplicates', 'dangling', 'index_anomalies')},
            'coverage': {}, 'historical_state': {'available': False, 'reason': 'not_requested'},
        }
        stats = {
            **dict.fromkeys(('active_memories', 'pinned_memories', 'archived_memories', 'tombstones',
                             'events_total', 'event_stages_total', 'versions_total', 'vectors_total'), 0),
            'embedding_model': str(configured_embedding_model or ''), 'vector_dimensions': {},
        }
        db, checks, timed_out = Path(db_path), [], False
        if not db.is_file():
            _check(checks, 'H-0', 'Brain 数据库就绪检查', 'warn', '数据库不存在',
                   '当前角色目录尚未初始化 brain.db。', obj=str(db), basis='文件存在性只读核验',
                   source='filesystem', confidence='高可信（精确事实）')
            report = _scan_report(checks, stats, scope, period, False, started, timeout_s)
            report['summary'].update(status='attention', status_label='尚未生成 brain.db')
            if persist:
                _save_report(root, role_id, report)
            return report

        sampled_events = None
        with closing(_ro_connect(db)) as conn:
            if conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal':
                conn.execute('BEGIN DEFERRED')  # Keep one snapshot without blocking commits.
            try:
                tables, mem_rows, sidecar_rows = _read_health_memory_rows(conn, deadline)
                _guard(deadline)
                event_total = conn.execute('SELECT COUNT(*) FROM events').fetchone()[0] if 'events' in tables else 0
                stage_total = conn.execute('SELECT COUNT(*) FROM event_stages').fetchone()[0] if 'event_stages' in tables else 0
                version_total, empty_versions = (conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(CASE WHEN TRIM(COALESCE(old_content, '')) = '' THEN 1 ELSE 0 END), 0) FROM versions"
                ).fetchone() if 'versions' in tables else (0, 0))
                event_rows = conn.execute('SELECT * FROM events LIMIT ?', (EVENT_ROW_LIMIT,)).fetchall() if 'events' in tables else []
                events_sampled = event_total > len(event_rows)
                if events_sampled:
                    sampled_events = {'checked': len(event_rows), 'total': event_total}
                _guard(deadline)
                vector_rows = conn.execute('SELECT memory_id, dim, content_hash, length(vector) AS bytes FROM vectors').fetchall() if 'vectors' in tables else []
                _guard(deadline)
                tombstones = conn.execute('SELECT COUNT(*) FROM tombstones').fetchone()[0] if 'tombstones' in tables else 0

                live_mems = [r for r in mem_rows if not r['is_tombstone'] and not r['is_deleted']]
                active_mems = [r for r in live_mems if r['bucket'] != 'archive']
                live_ids = {r['id'] for r in live_mems}
                stats.update(
                    active_memories=len(active_mems), pinned_memories=sum(1 for r in active_mems if r['pinned']),
                    archived_memories=len(live_mems) - len(active_mems), tombstones=tombstones,
                    events_total=event_total, event_stages_total=stage_total,
                    versions_total=version_total, vectors_total=len(vector_rows),
                )
                _check_distribution(checks, live_mems, stats)
                _check_duplicates(checks, active_mems)
                dangling = _check_memory_links(conn, tables, checks, active_mems, live_ids, sidecar_rows, deadline)
                ev_links = _check_events(conn, tables, checks, live_ids, event_rows, event_total, events_sampled,
                                         deadline, archived_ids={r['id'] for r in live_mems if r['bucket'] == 'archive'})
                _check_integrity(conn, checks, live_mems, empty_versions, deadline)
                vec_by_id, vector_identity, vector_issues = _check_retrieval_index(
                    conn, tables, checks, active_mems, live_ids, vector_rows, configured_embedding_model, deadline)
                stats.update(embedding_model=vector_identity['stored_model'] or vector_identity['configured_model'],
                             vector_dimensions=vector_identity['dimensions'])
                if range_requested:
                    _scan_dated_changes(conn, tables, checks, period, dt_from, dt_to, deadline,
                                        mem_rows=mem_rows, event_rows=event_rows, event_total=event_total,
                                        events_sampled=events_sampled, stage_total=stage_total, version_total=version_total,
                                        dangling_evidences=dangling, ev_link_issues=ev_links,
                                        vec_by_id=vec_by_id, vector_identity=vector_identity, vector_issues=vector_issues)
            except _ScanTimeout:
                timed_out = True

        timed_out = timed_out or _deadline_reached(deadline)
        rdir = _role_dir(root, role_id)
        if not timed_out:
            timed_out = _scan_runtime_logs(checks, rdir, deadline, range_requested=range_requested,
                                           from_date=from_date, to_date=to_date, dt_from=dt_from, dt_to=dt_to)
        if not timed_out:
            _check_background_maintenance(checks, experience_status, judge_status)
        if range_requested:
            _scan_historical_snapshots(root, role_id, rdir, period, dt_from, dt_to, timed_out)

        report = _scan_report(checks, stats, scope, period, timed_out, started, timeout_s)
        report.update(sampled_events=sampled_events, timeout_s=timeout_s)
        if persist:
            _save_report(root, role_id, report)
        return report
    finally:
        _SCAN_LOCK.release()


def _scan_report(checks, stats, scope, period, timed_out, started, timeout_s):
    skipped = []
    if timed_out:
        done_ids = {c['id'] for c in checks}
        skipped = [cid for cid in ALL_CHECK_IDS if cid not in done_ids]
        _check(checks, 'H-T', '巡检执行时限与完成度', 'warn', '本轮巡检未完成（超时）',
               f'已达到 {timeout_s:.1f} 秒执行时限，未执行：{"、".join(skipped) or "无"}。未执行的检查不会被标为通过，请稍后重试或缩小检查范围。',
               obj='scan deadline / per-stage work budget',
               basis=f'started={started:.3f}s, deadline={started + timeout_s:.3f}s',
               source='brain_health.run_health_scan', confidence='确定（时间预算）')
    counts = Counter(c['severity'] for c in checks)
    warn_count, error_count = counts['warn'], counts['error']
    if timed_out and scope['requested_range'] and not period.get('growth'):
        period['status'] = 'incomplete'
        period.setdefault('reason', 'scan_timeout_before_period_complete')
    period['state'] = period_state(period)
    for check in checks:
        check.setdefault('scope', 'current')
    return {
        'schema_version': 2, 'scanned_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'duration_ms': round((time.monotonic() - started) * 1000), 'read_only': True,
        'runtime': runtime_identity(), 'from_date': scope['from_date'], 'to_date': scope['to_date'],
        'scope': scope, 'period': period, 'stats': stats, 'incomplete': timed_out, 'timed_out': timed_out,
        'completed_checks': [c['id'] for c in checks if c['id'] != 'H-T'], 'skipped_checks': skipped,
        'summary': {
            'status': 'incomplete' if timed_out else ('error' if error_count else ('warn' if warn_count else 'good')),
            'status_label': ('本轮巡检未完成（超时），未执行项不等同通过' if timed_out
                             else (f'发现 {warn_count + error_count} 项需关注' if (warn_count or error_count) else '系统健康，零异常')),
            'incomplete': timed_out, 'total_checks': len(checks),
            'good_count': counts['good'], 'warn_count': warn_count, 'error_count': error_count,
        },
        'checks': checks,
    }


def health_period_lines(period, *, details=True):
    lines, state = [], period.get('state') or period_state(period)
    if state == 'incomplete':
        lines.append('- 指定期间检查未完成，计数未统计，不能把缺失当成 0。')
    else:
        g = period.get('growth') or {}
        lines.append(f"- 期间新增记忆：{g.get('memories_created', 0)} 条；事件：{g.get('events_created', 0)} 个；"
                     f"阶段：{g.get('event_stages', 0)} 个；版本：{g.get('versions', 0)} 条；认知版本变更：{g.get('learned_context_changes', 0)} 条")
        for key, label in (('duplicates', '重复'), ('dangling', '断链/悬空引用'), ('index_anomalies', '索引异常')):
            sec = period.get(key) or {}
            lines.append(f"- 期间{label}：{sec.get('count', 0)} 项")
            if details:
                lines.extend(f"  - {ev.get('label')}: {ev.get('note')}" for ev in (sec.get('evidences') or [])[:5])
        if (period.get('coverage') or {}).get('note'):
            lines.append(f"- 期间证据边界：{period['coverage']['note']}")
    hist = period.get('historical_state') or {}
    if state == 'incomplete':
        lines.append('- 历史快照：本轮未完成，不判断有没有快照。')
    elif state == 'single_snapshot':
        lines.append(f"- 历史快照：{hist.get('observations', 0)} 次完整记录，变化未知（{hist.get('reason') or '快照不足'}）。{hist.get('limit') or ''}")
    elif state == 'delta':
        delta = hist.get('delta') or {}
        lines.append(f"- 历史快照：{hist.get('observations', 0)} 次；活跃记忆变化 {delta.get('active_memories')}，事件变化 {delta.get('events_total')}；{hist.get('limit', '')}")
        if hist.get('coverage') == 'partial':
            lines.append(f"- 历史快照覆盖不足：{hist.get('reason', '')}")
    else:
        lines.append(f"- 历史快照：缺失（{hist.get('reason', 'no_snapshot_in_range')}）；只报告有库内时间字段支持的期间变化，不推断当时整体健康状态。")
    return lines


def export_report(report, fmt='markdown'):
    """Export strictly sanitized report text without full private memory contents."""
    if not isinstance(report, dict):
        return ''
    if fmt == 'json':
        return json.dumps(report, ensure_ascii=False, indent=2)
    s, scope, period, rt = report.get('summary', {}), report.get('scope') or {}, report.get('period') or {}, report.get('runtime') or {}
    lines = [
        '# VEIL Brain 记忆健康检查报告（严格只读脱敏摘要）',
        f"- 检查时间：{report.get('scanned_at', '未知')}",
        f"- 耗时：{report.get('duration_ms', 0)} ms（零写操作，零外部 Token 消耗）",
        f"- 数据范围：{scope.get('label') or '全库当前'}",
        f"- 运行代码：{rt.get('code_version') or '未知'}；进程启动：{rt.get('process_started_at') or '未知'}",
        f"- 整体状态：{s.get('status_label', '未知')}（正常 {s.get('good_count', 0)} / 关注 {s.get('warn_count', 0)}）",
    ]
    if report.get('from_date') or report.get('to_date'):
        lines.append(f"- 指定期间：{report.get('from_date') or '最早'} 至 {report.get('to_date') or '最新'}")
    lines.append('')
    if period.get('requested'):
        lines.extend(['## 指定期间变化与异常（与全库当前状态分开）', *health_period_lines(period), ''])
    lines.append('## 全库当前状态检查明细')
    for chk in report.get('checks', []):
        lines.extend([
            f"### [{chk.get('id')}] {chk.get('title')} — {chk.get('status_label')}",
            f"- 数据范围：{_SCOPE_LABELS.get(chk.get('scope'), '全库当前')}",
            f"- 影响范围：{chk.get('impact')}",
            f"- 检查对象：{chk.get('object')} | 可信度：{chk.get('confidence')}",
            *(f"  - {ev.get('label')}: {ev.get('note')}" + (f"（依据：{ev['basis']}）" if ev.get('basis') else '')
              for ev in chk.get('evidences', [])[:10]),
            '',
        ])
    return '\n'.join(lines)


def health_report_payload(report, *, markdown=False):
    period = (report or {}).get('period') or {}
    payload = {'schema_version': 1, 'read_only': True, 'report': report,
               'period_lines': health_period_lines(period) if period.get('requested') else []}
    if markdown and report:
        payload['markdown'] = export_report(report)
    return payload


def night_window_for(cfg):
    autonomy = getattr(cfg, 'autonomy', None) or {}
    hours = autonomy.get('quiet_hours') if isinstance(autonomy, dict) else None
    return hours if isinstance(hours, (list, tuple)) and len(hours) == 2 else DEFAULT_NIGHT_WINDOW


def in_night_window(now, window):
    (sh, sm), (eh, em) = window
    start, end, current = int(sh) * 60 + int(sm), int(eh) * 60 + int(em), now.hour * 60 + now.minute
    return True if start == end else (start <= current < end if start < end else (current >= start or current < end))


def health_target(hub):
    """Resolve the role's health scan target from the live hub, or None before ready."""
    chat = getattr(hub, 'chat', None)
    cfg, store = getattr(chat, 'cfg', None), getattr(chat, 'store', None)
    if chat is None or cfg is None or store is None:
        return None
    data_root = getattr(hub, 'data_root', None) or Path(store.root)
    authority = getattr(getattr(chat, 'memory', None), 'brain_authority', None)
    db_path = Path(authority.db_path) if getattr(authority, 'db_path', None) else Path(data_root) / cfg.id / 'brain.db'
    return chat, data_root, cfg.id, db_path


def run_target_health_scan(target, *, from_date='', to_date=''):
    chat, data_root, role_id, db_path = target
    memory, experience = getattr(chat, 'memory', None), getattr(chat, 'experience', None)
    judge, authority = getattr(memory, 'judge', None), getattr(memory, 'brain_authority', None)
    configured_model = ''
    if authority is not None and hasattr(authority, 'embedding_model'):
        try:
            configured_model = authority.embedding_model() or ''
        except Exception:
            configured_model = ''
    return run_health_scan(
        data_root, role_id, db_path, from_date=from_date, to_date=to_date,
        experience_status=experience.status() if experience else None,
        judge_status=judge.status() if judge else None,
        configured_embedding_model=configured_model, timeout_s=5.0,
    )


def _run_health_scheduler_tick(hub, last_run_at=0.0):
    """Execute one health scheduler tick and persist success or failure status."""
    target = health_target(hub)
    if target is None:
        return last_run_at, False
    chat, data_root, role_id, _ = target
    schedule = 'unknown'
    try:
        settings = load_health_settings(data_root, role_id)
        schedule = settings.get('schedule') or 'unknown'
        if not settings.get('enabled') or schedule == 'manual_only' or (settings.get('idle_only', True) and getattr(hub, 'busy', False)):
            return last_run_at, False
        now = datetime.now()
        if schedule == 'daily_night' and not in_night_window(now, night_window_for(chat.cfg)):
            return last_run_at, False
        min_gap = 6 * 3600 if schedule == 'every_6h' else 20 * 3600
        for stamp in ((load_latest_report(data_root, role_id) or {}).get('scanned_at'),
                      (load_scheduler_status(data_root, role_id) or {}).get('time')):
            if (dt := _parse_dt(stamp)) and 0 <= (now - dt).total_seconds() < min_gap:
                return last_run_at, False
        if time.time() - last_run_at < min_gap:
            return last_run_at, False
        report = run_target_health_scan(target)
        status = {'status': 'ok', 'incomplete': bool((report or {}).get('incomplete'))}
    except Exception as exc:
        _LOGGER.warning('veil-p5-health scheduler failed: %s: %s', type(exc).__name__, str(exc)[:200])
        status = {'status': 'error', 'error_type': type(exc).__name__, 'detail': str(exc)[:300]}
    status.update(time=datetime.now().astimezone().isoformat(timespec='seconds'), schedule=schedule)
    _save_scheduler_status(data_root, role_id, status)
    return time.time(), status['status'] == 'ok'


def start_health_scheduler(hub, *, interval_seconds=600, after_tick=None):
    """Run the existing health and maintenance cadence without a model wake."""
    def _loop():
        last_run_at = 0.0
        while not getattr(hub, 'stopped', False):
            time.sleep(interval_seconds)
            if not getattr(hub, 'stopped', False):
                last_run_at, _ = _run_health_scheduler_tick(hub, last_run_at)
                if after_tick:
                    after_tick(hub)
    thread = threading.Thread(target=_loop, name='veil-p5-health', daemon=True)
    thread.start()
    return thread
