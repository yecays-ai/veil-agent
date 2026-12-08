"""P5: Strictly read-only Brain health inspection, periodic scheduling, and sanitized reporting.

Never deletes, merges, archives, or mutates memories, events, versions, or tombstones in brain.db.
Opens brain.db strictly with ?mode=ro URI and enforces bounded sampling and execution time.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from veil.brain.storage.brain_read import connect_readonly as _ro_connect, record_wall_time as _parse_dt
from veil.brain.health_checks import (
    _ScanTimeout, _check_duplicates, _check_events, _check_memory_links,
    _check_retrieval_index, _deadline_reached, _guard, _safe_title,
)

DEFAULT_HEALTH_SETTINGS = {
    'enabled': True,
    'schedule': 'daily_night',  # daily_night | every_6h | manual_only
    'idle_only': True,
}
VALID_SCHEDULES = ('daily_night', 'every_6h', 'manual_only')
_SCAN_LOCK = threading.Lock()
_ACTIVE_SCAN = False
_SETTINGS_LOCK = threading.Lock()
ALL_CHECK_IDS = ('H-1', 'H-2', 'H-3', 'H-4', 'H-6', 'H-7')
# Ticket 478: the health report must identify the code that actually produced it. The module was
# imported when the running process started; a newer checkout on disk must not be claimed.
_PROCESS_STARTED_AT = datetime.now().astimezone().isoformat(timespec='seconds')


def _loaded_code_version():
    version = 'unknown'
    try:
        root = Path(__file__).resolve().parents[2]
        if (root / '.git').exists():
            result = subprocess.run(
                ['git', '-C', str(root), 'rev-parse', '--short', 'HEAD'],
                capture_output=True, text=True, timeout=2)
            if result.returncode == 0 and result.stdout.strip():
                version = result.stdout.strip()
    except Exception:
        pass
    return version


_LOADED_CODE_VERSION = _loaded_code_version()


def runtime_identity():
    return {'code_version': _LOADED_CODE_VERSION, 'process_started_at': _PROCESS_STARTED_AT}
# The health scan must not assume one embedding size: the model identity and the dimensions the
# database actually stores are the source of truth (same rule as P6-S1 G-A14 in recall).
VECTOR_MODEL_META = 'embedding_model'
# Sanitized report sample limits; totals are always counted separately and never implied by a sample.
PERIOD_EVIDENCE_LIMIT = 30
# Ticket 456 review: the daily-night slot follows the same 01:00-06:00 window the repository
# already uses for autonomy quiet hours, unless the role configures its own.
DEFAULT_NIGHT_WINDOW = ((1, 0), (6, 0))
# H-5 samples the newest-event scan; totals always come from COUNT(*) so a bound never lies.
EVENT_ROW_LIMIT = 20000


def _now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def _range_bounds(from_date='', to_date=''):
    dt_from = None
    dt_to = None
    if isinstance(from_date, str) and from_date.strip():
        dt_from = datetime.strptime(from_date.strip()[:10], '%Y-%m-%d')
    if isinstance(to_date, str) and to_date.strip():
        dt_to = datetime.strptime(to_date.strip()[:10], '%Y-%m-%d') + timedelta(days=1)
    return dt_from, dt_to


def _role_dir(data_root, role_id):
    return Path(data_root) / str(role_id)


def health_reports_dir(root, role_id):
    return _role_dir(root, role_id) / 'health-reports'


def scheduler_status_path(root, role_id):
    return health_reports_dir(root, role_id) / 'scheduler-status.json'


def load_scheduler_status(root, role_id):
    path = scheduler_status_path(root, role_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _save_scheduler_status(root, role_id, payload):
    try:
        rdir = health_reports_dir(root, role_id)
        rdir.mkdir(parents=True, exist_ok=True)
        tmp = rdir / '.scheduler-status.tmp'
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(scheduler_status_path(root, role_id))
    except OSError:
        pass


def load_health_settings(root, role_id):
    path = _role_dir(root, role_id) / 'health-settings.json'
    if not path.is_file():
        return dict(DEFAULT_HEALTH_SETTINGS)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return dict(DEFAULT_HEALTH_SETTINGS)
    except (OSError, ValueError):
        return dict(DEFAULT_HEALTH_SETTINGS)
    schedule = data.get('schedule') if data.get('schedule') in VALID_SCHEDULES else DEFAULT_HEALTH_SETTINGS['schedule']
    return {
        'enabled': bool(data.get('enabled', DEFAULT_HEALTH_SETTINGS['enabled'])),
        'schedule': schedule,
        'idle_only': bool(data.get('idle_only', DEFAULT_HEALTH_SETTINGS['idle_only'])),
    }


def save_health_settings(root, role_id, payload):
    if not isinstance(payload, dict):
        raise ValueError('无效的健康检查配置。')
    # Read, merge and write in one critical section: two saves must not restore each other's fields.
    with _SETTINGS_LOCK:
        current = load_health_settings(root, role_id)
        if 'enabled' in payload:
            if type(payload['enabled']) is not bool:
                raise ValueError('enabled 必须是布尔值。')
            current['enabled'] = payload['enabled']
        if 'schedule' in payload:
            if payload['schedule'] not in VALID_SCHEDULES:
                raise ValueError('无效的检查周期。')
            current['schedule'] = payload['schedule']
        if 'idle_only' in payload:
            if type(payload['idle_only']) is not bool:
                raise ValueError('idle_only 必须是布尔值。')
            current['idle_only'] = payload['idle_only']
        rdir = _role_dir(root, role_id)
        rdir.mkdir(parents=True, exist_ok=True)
        target = rdir / 'health-settings.json'
        tmp = rdir / '.health-settings.tmp'
        tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(target)
        return current


def load_latest_report(root, role_id, from_date='', to_date=''):
    # The endpoint can only serve the last report, so a requested range never relabels it.
    if from_date or to_date:
        _range_bounds(from_date, to_date)  # malformed dates raise instead of being echoed back
    rdir = health_reports_dir(root, role_id)
    latest = rdir / 'latest.json'
    if not latest.is_file():
        return None
    try:
        report = json.loads(latest.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def load_snapshots(root, role_id, limit=30):
    return []


def _save_report(root, role_id, report):
    """Persist the latest health report atomically."""
    rdir = health_reports_dir(root, role_id)
    rdir.mkdir(parents=True, exist_ok=True)
    latest = rdir / 'latest.json'
    tmp = rdir / '.latest.tmp'
    with tmp.open('w', encoding='utf-8') as fh:
        fh.write(json.dumps(report, ensure_ascii=False, indent=2))
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(latest)


def run_health_scan(root, role_id, db_path, *, from_date='', to_date='',
                    experience_status=None, judge_status=None,
                    learned_status=None, timeout_s=5.0, vector_sample_limit=300,
                    configured_embedding_model='', persist=True):
    """Execute deterministic, strictly read-only P5 inspection against brain.db and logs."""
    global _ACTIVE_SCAN
    with _SCAN_LOCK:
        if _ACTIVE_SCAN:
            raise RuntimeError('health_scan_in_progress')
        _ACTIVE_SCAN = True

    started = time.monotonic()
    deadline = started + max(1.0, float(timeout_s))
    try:
        dt_from, dt_to = _range_bounds(from_date, to_date)
        range_requested = bool(dt_from or dt_to)
        scope = {
            'current_state': True,
            'requested_range': range_requested,
            'from_date': from_date,
            'to_date': to_date,
            'label': '全库当前 + 指定期间' if range_requested else '全库当前',
        }
        db = Path(db_path)
        checks = []
        timed_out = False
        # Defined before the guarded block so a timeout before loading can still build a report.
        event_total = 0
        event_rows = []
        events_sampled = False
        period = {
            'requested': range_requested,
            'from_date': from_date,
            'to_date': to_date,
            'status': 'unavailable' if range_requested else 'not_requested',
            'growth': {},
            **{key: {'count': 0, 'evidences': []} for key in
               ('duplicates', 'fragments', 'dangling', 'index_anomalies')},
            'coverage': {},
            'historical_state': {'available': False, 'reason': 'not_requested'},
        }
        stats = {
            **dict.fromkeys(('active_memories', 'pinned_memories', 'archived_memories', 'tombstones',
                             'events_total', 'event_stages_total', 'versions_total', 'vectors_total'), 0),
            'embedding_model': str(configured_embedding_model or ''),
            'vector_dimensions': {},
        }

        if not db.is_file():
            report = {
                'schema_version': 2,
                'scanned_at': _now_iso(),
                'duration_ms': 0,
                'read_only': True,
                'from_date': from_date,
                'to_date': to_date,
                'scope': scope,
                'period': period,
                'stats': stats,
                'summary': {'status': 'attention', 'status_label': '尚未生成 brain.db', 'total_checks': 1, 'good_count': 0, 'warn_count': 1, 'error_count': 0},
                'checks': [{
                    'id': 'H-0',
                    'title': 'Brain 数据库就绪检查',
                    'severity': 'warn',
                    'status_label': '数据库不存在',
                    'impact': '当前角色目录尚未初始化 brain.db。',
                    'object': str(db),
                    'basis': '文件存在性只读核验',
                    'source': 'filesystem',
                    'confidence': '高可信（精确事实）',
                    'evidences': [],
                }],
                'incomplete': False,
            }
            if persist:
                _save_report(root, role_id, report)
            return report

        conn = _ro_connect(db)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            _guard(deadline)
            mem_rows = conn.execute(
                'SELECT id, title, name, created, bucket, type, importance, pinned, '
                'vector_state, is_tombstone, is_deleted, body, body_sha256, raw_markdown, why_remembered '
                'FROM memories'
            ).fetchall() if 'memories' in tables else []

            _guard(deadline)
            sidecar_columns = set()
            if 'sidecar_state' in tables:
                sidecar_columns = {row[1] for row in conn.execute('PRAGMA table_info(sidecar_state)')}
            if 'sidecar_state' not in tables:
                sidecar_rows = []
            elif 'sources_json' in sidecar_columns:
                sidecar_rows = conn.execute(
                    'SELECT memory_id, locked, links_json, sources_json, merged_into FROM sidecar_state'
                ).fetchall()
            else:
                sidecar_rows = conn.execute(
                    'SELECT memory_id, locked, links_json, merged_into FROM sidecar_state'
                ).fetchall()

            # Counts are exact; only bounded detail rows are loaded for the per-check samples.
            _guard(deadline)
            event_total = conn.execute('SELECT COUNT(*) FROM events').fetchone()[0] if 'events' in tables else 0
            stage_total = conn.execute('SELECT COUNT(*) FROM event_stages').fetchone()[0] if 'event_stages' in tables else 0
            version_total = 0
            empty_versions = 0
            if 'versions' in tables:
                version_total, empty_versions = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(CASE WHEN TRIM(COALESCE(old_content, '')) = '' THEN 1 ELSE 0 END), 0) "
                    'FROM versions').fetchone()
            event_rows = conn.execute('SELECT * FROM events LIMIT ?', (EVENT_ROW_LIMIT,)).fetchall() if 'events' in tables else []
            events_sampled = event_total > len(event_rows)
            _guard(deadline)
            vector_rows = conn.execute(
                'SELECT memory_id, dim, content_hash, length(vector) AS bytes FROM vectors').fetchall() if 'vectors' in tables else []
            tomb_rows = conn.execute('SELECT memory_id, deleted_at FROM tombstones').fetchall() if 'tombstones' in tables else []

            # Vector identity: never assume a dimension. `meta.embedding_model` is what the writer
            # recorded; the configured model comes from the live role settings. Dimensions are
            # reported as stored, and a dimension only counts as unexpected relative to the rest of
            # this database (or the configured model identity), not against a constant.
            stored_embedding_model = ''
            if 'meta' in tables:
                try:
                    meta_row = conn.execute(
                        'SELECT value FROM meta WHERE key=?', (VECTOR_MODEL_META,)).fetchone()
                    stored_embedding_model = str((meta_row[0] if meta_row else '') or '').strip()
                except sqlite3.Error:
                    stored_embedding_model = ''
            configured_model = str(configured_embedding_model or '').strip()
            dim_counts = {}
            for vr in vector_rows:
                try:
                    dim = int(vr['dim'] or 0)
                except (TypeError, ValueError):
                    dim = 0
                dim_counts[dim] = dim_counts.get(dim, 0) + 1
            dominant_dim = (max(dim_counts, key=lambda key: (dim_counts[key], key)) if dim_counts else 0)
            mixed_dims = len([dim for dim, count in dim_counts.items() if dim > 0 and count > 0]) > 1
            vector_identity = {
                'configured_model': configured_model,
                'stored_model': stored_embedding_model,
                'model_mismatch': bool(configured_model and stored_embedding_model
                                       and configured_model != stored_embedding_model),
                'model_recorded': bool(stored_embedding_model),
                'dimensions': {str(dim): count for dim, count in sorted(dim_counts.items())},
                'dominant_dim': dominant_dim,
                'mixed_dimensions': mixed_dims,
            }
            stats['embedding_model'] = stored_embedding_model or configured_model
            stats['vector_dimensions'] = vector_identity['dimensions']

            active_mems = [r for r in mem_rows if not r['is_tombstone'] and not r['is_deleted'] and r['bucket'] != 'archive']
            archived_mems = [r for r in mem_rows if not r['is_tombstone'] and not r['is_deleted'] and r['bucket'] == 'archive']
            live_ids = {r['id'] for r in mem_rows if not r['is_tombstone'] and not r['is_deleted']}
            active_ids = {r['id'] for r in active_mems}

            stats.update({
                'active_memories': len(active_mems),
                'pinned_memories': sum(1 for r in active_mems if r['pinned']),
                'archived_memories': len(archived_mems),
                'tombstones': len(tomb_rows),
                'events_total': event_total,
                'event_stages_total': stage_total,
                'versions_total': version_total,
                'vectors_total': len(vector_rows),
            })

            # H-1: Memory growth & distribution
            by_bucket = {}
            total_chars = 0
            for r in mem_rows:
                if r['is_tombstone'] or r['is_deleted']:
                    continue
                b = r['bucket'] or 'unknown'
                by_bucket[b] = by_bucket.get(b, 0) + 1
                total_chars += len(r['body'] or '')
            checks.append({
                'id': 'H-1',
                'title': '记忆增长与各层数据分布',
                'severity': 'good',
                'status_label': '分布正常',
                'impact': f"活跃记忆 {len(active_mems)} 条（置顶 {stats['pinned_memories']} 条），已归档 {len(archived_mems)} 条，事件故事 {event_total} 段，累计正文 {total_chars:,} 字。",
                'object': 'memories / events / versions / learned-context',
                'basis': f"分桶分布：{', '.join(f'{k}={v}' for k, v in sorted(by_bucket.items())) or '无'}",
                'source': 'brain.db (mode=ro)',
                'confidence': '高可信（精确 SQLite 统计）',
                'evidences': [],
            })

            _check_duplicates(checks, active_mems)
            _check_memory_links(conn, tables, checks, active_mems, live_ids, sidecar_rows, deadline)
            _check_events(conn, tables, checks, live_ids, event_rows, event_total, events_sampled, deadline)
            # H-6: Data integrity & versions
            _guard(deadline)
            integrity_issues = []
            try:
                qc = conn.execute('PRAGMA quick_check').fetchone()
                if not qc or qc[0] != 'ok':
                    integrity_issues.append({'label': 'SQLite quick_check', 'note': str(qc[0] if qc else 'failed')})
            except sqlite3.Error as exc:
                integrity_issues.append({'label': 'SQLite quick_check', 'note': str(exc)})

            crlf_count = 0
            sha_mismatch = []
            for i, r in enumerate(mem_rows):
                if i % 500 == 0:
                    _guard(deadline)
                if r['is_tombstone'] or r['is_deleted']:
                    continue
                if isinstance(r['raw_markdown'], str) and '\r\n' in r['raw_markdown']:
                    crlf_count += 1
                calc = hashlib.sha256((r['body'] or '').encode('utf-8')).hexdigest()
                if r['body_sha256'] and calc != r['body_sha256']:
                    sha_mismatch.append({'memId': r['id'], 'label': _safe_title(r['title'], r['id']), 'note': 'body_sha256 与正文实际哈希不一致'})

            all_h6 = integrity_issues + sha_mismatch
            h6_warn = bool(all_h6 or empty_versions > 0)
            checks.append({
                'id': 'H-6',
                'title': '数据库完整性与版本账本校验',
                'severity': 'warn' if h6_warn else 'good',
                'status_label': '发现校验异常' if all_h6 else (f"{crlf_count} 条含 CRLF 换行" if crlf_count else '完整性良好'),
                'impact': (f"PRAGMA quick_check 与版本核验发现 {len(all_h6)} 项异常，{empty_versions} 条空版本；另有 {crlf_count} 条卡片使用 CRLF 换行（已知历史格式特征）。"
                           if (h6_warn or crlf_count) else 'SQLite quick_check 通过，正文哈希与版本记录全部一致。'),
                'object': 'PRAGMA quick_check / body_sha256 / versions / raw_markdown',
                'basis': f"SQLite quick_check + UTF-8 SHA-256 + CRLF 统计 ({crlf_count} 条)",
                'source': 'brain.db (mode=ro)',
                'confidence': '高可信（确定性密码学/结构校验）',
                'evidences': all_h6[:15],
            })

            _check_retrieval_index(checks, active_mems, live_ids, vector_rows,
                                   vector_identity, dim_counts, [], deadline)
        except _ScanTimeout:
            timed_out = True
        finally:
            conn.close()

        timed_out = timed_out or _deadline_reached(deadline)

        skipped_checks = []
        if timed_out:
            done_ids = {c['id'] for c in checks}
            skipped_checks = [cid for cid in ALL_CHECK_IDS if cid not in done_ids]
            checks.append({
                'id': 'H-T',
                'title': '巡检执行时限与完成度',
                'severity': 'warn',
                'status_label': '本轮巡检未完成（超时）',
                'impact': (f'已达到 {max(1.0, float(timeout_s)):.1f} 秒执行时限，未执行：{"、".join(skipped_checks) or "无"}。'
                           '未执行的检查不会被标为通过，请稍后重试或缩小检查范围。'),
                'object': 'scan deadline / per-stage work budget',
                'basis': f'started={started:.3f}s, deadline={deadline:.3f}s',
                'source': 'brain_health.run_health_scan',
                'confidence': '确定（时间预算）',
                'evidences': [],
            })

        warn_count = sum(1 for c in checks if c['severity'] == 'warn')
        error_count = sum(1 for c in checks if c['severity'] == 'error')
        good_count = sum(1 for c in checks if c['severity'] == 'good')
        elapsed_ms = round((time.monotonic() - started) * 1000)

        if range_requested and not period.get('growth'):
            period['status'] = period.get('status') if period.get('status') == 'incomplete' else 'incomplete'
            period.setdefault('reason', 'scan_timeout_before_period_complete')
        for check in checks:
            check.setdefault('scope', 'current')
        report = {
            'schema_version': 2,
            'scanned_at': _now_iso(),
            'duration_ms': elapsed_ms,
            'read_only': True,
            'runtime': runtime_identity(),
            'from_date': from_date,
            'to_date': to_date,
            'scope': scope,
            'period': period,
            'stats': stats,
            'incomplete': timed_out,
            'sampled_events': ({'checked': len(event_rows), 'total': event_total}
                               if event_total and events_sampled else None),
            'timed_out': timed_out,
            'completed_checks': [c['id'] for c in checks if c['id'] != 'H-T'],
            'skipped_checks': skipped_checks,
            'timeout_s': max(1.0, float(timeout_s)),
            'summary': {
                'status': 'incomplete' if timed_out else ('error' if error_count else ('warn' if warn_count else 'good')),
                'status_label': ('本轮巡检未完成（超时），未执行项不等同通过' if timed_out
                                 else (f'发现 {warn_count + error_count} 项需关注' if (warn_count or error_count) else '系统健康，零异常')),
                'incomplete': timed_out,
                'total_checks': len(checks),
                'good_count': good_count,
                'warn_count': warn_count,
                'error_count': error_count,
            },
            'checks': checks,
        }
        if persist:
            _save_report(root, role_id, report)
        return report
    finally:
        with _SCAN_LOCK:
            _ACTIVE_SCAN = False


def export_report(report, fmt='markdown'):
    """Export strictly sanitized report text without full private memory contents."""
    if not isinstance(report, dict):
        return ''
    if fmt == 'json':
        return json.dumps(report, ensure_ascii=False, indent=2)
    s = report.get('summary', {})
    scope = report.get('scope') or {}
    period = report.get('period') or {}
    lines = [
        '# VEIL Brain 记忆健康检查报告（严格只读脱敏摘要）',
        f"- 检查时间：{report.get('scanned_at', '未知')}",
        f"- 耗时：{report.get('duration_ms', 0)} ms（零写操作，零外部 Token 消耗）",
        f"- 数据范围：{scope.get('label') or '全库当前'}",
        f"- 运行代码：{((report.get('runtime') or {}).get('code_version')) or '未知'}；"
        f"进程启动：{((report.get('runtime') or {}).get('process_started_at')) or '未知'}",
        f"- 整体状态：{s.get('status_label', '未知')}（正常 {s.get('good_count', 0)} / 关注 {s.get('warn_count', 0)}）",
    ]
    if report.get('from_date') or report.get('to_date'):
        lines.append(f"- 指定期间：{report.get('from_date') or '最早'} 至 {report.get('to_date') or '最新'}")
    lines.append('')
    if period.get('requested'):
        lines.append('## 指定期间变化与异常（与全库当前状态分开）')
        if period.get('status') in ('incomplete', 'unavailable'):
            lines.append('- 指定期间检查未完成，计数未统计，不能把缺失当成 0。')
        else:
            growth = period.get('growth') or {}
            lines.append(f"- 期间新增记忆：{growth.get('memories_created', 0)} 条；"
                         f"事件：{growth.get('events_created', 0)} 个；阶段：{growth.get('event_stages', 0)} 个；"
                         f"版本：{growth.get('versions', 0)} 条；认知版本变更：{growth.get('learned_context_changes', 0)} 条")
            for key, label in (('duplicates', '重复'), ('fragments', '碎片'),
                               ('dangling', '断链/悬空引用'), ('index_anomalies', '索引异常')):
                section = period.get(key) or {}
                lines.append(f"- 期间{label}：{section.get('count', 0)} 项")
                for ev in (section.get('evidences') or [])[:5]:
                    lines.append(f"  - {ev.get('label')}: {ev.get('note')}")
            coverage = period.get('coverage') or {}
            if coverage.get('note'):
                lines.append(f"- 期间证据边界：{coverage['note']}")
        hist = period.get('historical_state') or {}
        if period.get('status') in ('incomplete', 'unavailable'):
            lines.append('- 历史快照：本轮未完成，不判断有没有快照。')
        elif hist.get('available') and hist.get('delta_known') is False:
            lines.append(f"- 历史快照：{hist.get('observations', 0)} 次完整记录，变化未知"
                         f"（{hist.get('reason') or '快照不足'}）。{hist.get('limit') or ''}")
        elif hist.get('available'):
            delta = hist.get('delta') or {}
            lines.append(f"- 历史快照：{hist.get('observations', 0)} 次；"
                         f"活跃记忆变化 {delta.get('active_memories')}，事件变化 {delta.get('events_total')}；"
                         f"{hist.get('limit', '')}")
            if hist.get('coverage') == 'partial':
                lines.append(f"- 历史快照覆盖不足：{hist.get('reason', '')}")
        else:
            lines.append(f"- 历史快照：缺失（{hist.get('reason', 'no_snapshot_in_range')}）；"
                         f"只报告有库内时间字段支持的期间变化，不推断当时整体健康状态。")
        lines.append('')
    lines.append('## 全库当前状态检查明细')
    for chk in report.get('checks', []):
        scope_label = {'current': '全库当前', 'current+range': '全库当前 + 指定期间',
                       'range': '指定期间', 'range (all logs)': '日志当前窗口',
                       'current+retained-history': '当前进程 + 历史日志窗口'}.get(
                           chk.get('scope'), '全库当前')
        lines.append(f"### [{chk.get('id')}] {chk.get('title')} — {chk.get('status_label')}")
        lines.append(f"- 数据范围：{scope_label}")
        lines.append(f"- 影响范围：{chk.get('impact')}")
        lines.append(f"- 检查对象：{chk.get('object')} | 可信度：{chk.get('confidence')}")
        for ev in chk.get('evidences', [])[:10]:
            basis = f"（依据：{ev['basis']}）" if ev.get('basis') else ''
            lines.append(f"  - {ev.get('label')}: {ev.get('note')}{basis}")
        lines.append('')
    return '\n'.join(lines)


def night_window_for(cfg):
    """The role's night quiet hours (already parsed by veil_agent), or the repository default."""
    autonomy = getattr(cfg, 'autonomy', None) or {}
    hours = autonomy.get('quiet_hours') if isinstance(autonomy, dict) else None
    if isinstance(hours, (list, tuple)) and len(hours) == 2:
        return hours
    return DEFAULT_NIGHT_WINDOW


def in_night_window(now, window):
    (start_h, start_m), (end_h, end_m) = window
    start = int(start_h) * 60 + int(start_m)
    end = int(end_h) * 60 + int(end_m)
    current = now.hour * 60 + now.minute
    if start == end:
        return True
    return start <= current < end if start < end else (current >= start or current < end)


_LOGGER = logging.getLogger(__name__)


def _run_health_scheduler_tick(hub, last_run_at=0.0):
    """Execute one health scheduler tick and persist success or failure status."""
    chat = getattr(hub, 'chat', None)
    cfg = getattr(chat, 'cfg', None)
    store = getattr(chat, 'store', None)
    if chat is None or cfg is None or store is None:
        return last_run_at, False
    data_root = getattr(hub, 'data_root', None) or Path(store.root)
    schedule = 'unknown'
    try:
        settings = load_health_settings(data_root, cfg.id)
        schedule = settings.get('schedule') or 'unknown'
        if not settings.get('enabled') or schedule == 'manual_only':
            return last_run_at, False
        if settings.get('idle_only', True) and getattr(hub, 'busy', False):
            return last_run_at, False
        if schedule == 'daily_night' and not in_night_window(datetime.now(), night_window_for(cfg)):
            # daily_night means the night slot, not "whatever time the app happened to start".
            return last_run_at, False
        now_ts = time.time()
        min_gap = 6 * 3600 if schedule == 'every_6h' else 20 * 3600
        for stamp in ((load_latest_report(data_root, cfg.id) or {}).get('scanned_at'),
                      (load_scheduler_status(data_root, cfg.id) or {}).get('time')):
            if (dt := _parse_dt(stamp)) and 0 <= (datetime.now() - dt).total_seconds() < min_gap:
                return last_run_at, False
        if now_ts - last_run_at < min_gap:
            return last_run_at, False
        memory = getattr(chat, 'memory', None)
        auth = getattr(memory, 'brain_authority', None)
        db_path = Path(auth.db_path) if auth is not None and getattr(auth, 'db_path', None) else Path(data_root) / cfg.id / 'brain.db'
        experience = getattr(chat, 'experience', None)
        judge = getattr(memory, 'judge', None)
        configured_model = ''
        if auth is not None and hasattr(auth, 'embedding_model'):
            try:
                configured_model = auth.embedding_model() or ''
            except Exception:
                configured_model = ''
        report = run_health_scan(
            data_root, cfg.id, db_path,
            experience_status=experience.status() if experience else None,
            judge_status=judge.status() if judge else None,
            configured_embedding_model=configured_model,
            timeout_s=5.0,
        )
        _save_scheduler_status(data_root, cfg.id, {
            'status': 'ok',
            'time': datetime.now().astimezone().isoformat(timespec='seconds'),
            'schedule': schedule,
            'incomplete': bool((report or {}).get('incomplete')),
        })
        return time.time(), True
    except Exception as exc:
        _LOGGER.warning('veil-p5-health scheduler failed: %s: %s', type(exc).__name__, str(exc)[:200])
        _save_scheduler_status(data_root, cfg.id, {
            'status': 'error',
            'time': datetime.now().astimezone().isoformat(timespec='seconds'),
            'schedule': schedule,
            'error_type': type(exc).__name__,
            'detail': str(exc)[:300],
        })
        return time.time(), False


def start_health_scheduler(hub, *, interval_seconds=600, after_tick=None):
    """Retired background veil-p5-health daemon thread; kept as a no-op for caller compatibility."""
    return None

