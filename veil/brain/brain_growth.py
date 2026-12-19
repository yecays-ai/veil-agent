"""Read-only Brain history: dated ledger statistics, changes and text diffs."""
import difflib
import json
from contextlib import closing
from datetime import datetime, timedelta

from veil.brain.storage.brain_events import event_payload
from veil.brain.storage.brain_read import connect_readonly as _ro_connect, record_wall_time as _parse_dt


def _json_load(text, default):
    try:
        val = json.loads(text) if isinstance(text, str) else text
        return val if val is not None else default
    except (ValueError, TypeError):
        return default


def _versions_query(conn, *, id_alias='vid', where='', order=''):
    v_cols = {c[1] for c in conn.execute('PRAGMA table_info(versions)')}
    id_col = 'version_id' if 'version_id' in v_cols else 'seq'
    content_col = 'content' if 'content' in v_cols else 'old_content'
    clauses = [f'SELECT {id_col} AS {id_alias}, memory_id, time, operation_reason, {content_col} AS content FROM versions']
    if where:
        clauses.append(f'WHERE {where}')
    if order:
        clauses.append(f'ORDER BY {order}')
    return ' '.join(clauses)


def compute_line_diff(old_text, new_text):
    old_lines = (old_text or '').splitlines()
    new_lines = (new_text or '').splitlines()
    return list(difflib.unified_diff(old_lines, new_lines, fromfile='旧版本', tofile='当前版本', lineterm='', n=2))


MAX_DATE_RANGE_DAYS = 366


def _resolve_date_range(range_key='7d', from_date='', to_date=''):
    today = datetime.now().date()
    if range_key == 'today':
        return today, today
    if range_key == '30d':
        return today - timedelta(days=29), today
    if range_key == 'custom' and from_date and to_date:
        try:
            d1 = datetime.strptime(from_date[:10], '%Y-%m-%d').date()
            d2 = datetime.strptime(to_date[:10], '%Y-%m-%d').date()
        except ValueError as exc:
            raise ValueError('日期格式无效，应为 YYYY-MM-DD。') from exc
        start_d, end_d = (d1, d2) if d1 <= d2 else (d2, d1)
        if (end_d - start_d).days + 1 > MAX_DATE_RANGE_DAYS:
            raise ValueError(f'自定义日期范围不能超过 {MAX_DATE_RANGE_DAYS} 天。')
        return start_d, end_d
    return today - timedelta(days=6), today


_INVALID_TX_STATUSES = {'failed', 'error', 'aborted', 'rolled_back', 'pending', 'rejected'}


def _is_valid_journal_status(status):
    st = str(status or '').strip().lower()
    if not st:
        return True
    return st not in _INVALID_TX_STATUSES


def _state_changes(operation, detail):
    """Decode both the write transaction and older standalone operations."""
    if operation == 'state':
        changes = []
        if detail.get('archived') is True:
            changes.append('archived')
        elif detail.get('archived') is False:
            changes.append('restored')
        if detail.get('deleted') is True:
            changes.append('deleted')
        elif detail.get('deleted') is False and 'restored' not in changes:
            changes.append('restored')
        return changes
    if operation in ('restore', 'unarchive'):
        return ['restored']
    if operation in ('archive', 'archived', 'merge'):
        return ['archived']
    if operation in ('delete', 'hard_delete', 'tombstone'):
        return ['deleted']
    return []


def growth_statistics(db, range_key='7d', from_date='', to_date='', *, connection=None):
    """Real-ledger memory & event growth analysis over today / 7d / 30d / custom range."""
    d_from, d_to = _resolve_date_range(range_key, from_date, to_date)
    days = []
    cur = d_from
    day_map = {}
    while cur <= d_to:
        dk = cur.strftime('%Y-%m-%d')
        row = {
            'date': dk,
            'label': '今天' if cur == datetime.now().date() else dk[5:].replace('-', '/'),
            'added': 0,
            'updated': 0,
            'archived': 0,
            'restored': 0,
            'deleted': 0,
            'other_state': 0,
            'events_created': 0,
            'events_updated': 0,
            'net_growth': 0,
            'cumulative': 0,
            'cumulative_created': 0,
            'by_type': {},
        }
        days.append(row)
        day_map[dk] = row
        cur += timedelta(days=1)

    summary = {
        'from_date': d_from.strftime('%Y-%m-%d'),
        'to_date': d_to.strftime('%Y-%m-%d'),
        'total_created': 0,
        'total_active': 0,
        'total_archived': 0,
        'total_deleted': 0,
        'total_events': 0,
        'actual_added': 0,
        'actual_updated': 0,
        'actual_archived': 0,
        'actual_restored': 0,
        'actual_deleted': 0,
        'events_created': 0,
        'events_updated': 0,
        'net_growth': 0,
        'history_incomplete': False,
        'history_incomplete_reason': '',
        'by_type': {},
        'by_bucket': {},
        'last_updated_at': datetime.now().isoformat(timespec='seconds'),
    }

    if db is None or not db.is_file():
        return {'summary': summary, 'days': days}

    conn = connection if connection is not None else _ro_connect(db)
    try:
        if connection is None:
            conn.execute('BEGIN DEFERRED')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        before_created = 0
        before_active_delta = 0
        journal_mids_with_state = set()

        if 'write_journal' in tables:
            for jr in conn.execute('SELECT time, operation, memory_id, detail_json, status FROM write_journal ORDER BY seq'):
                if not _is_valid_journal_status(jr['status']):
                    continue
                jdt = _parse_dt(jr['time'])
                if not jdt:
                    continue
                jd = jdt.date()
                dk = jd.strftime('%Y-%m-%d')
                op = (jr['operation'] or '').strip().lower()
                mid = jr['memory_id'] or ''
                changes = _state_changes(op, _json_load(jr['detail_json'], {}))
                for change in changes:
                    if mid:
                        journal_mids_with_state.add(mid)
                    if jd < d_from:
                        before_active_delta += 1 if change == 'restored' else -1
                    elif dk in day_map:
                        day_map[dk][change] += 1
                        summary[f'actual_{change}'] += 1
                if not changes and op == 'state' and dk in day_map:
                    day_map[dk]['other_state'] += 1

        unlogged_inactive = 0
        if 'memories' in tables:
            for r in conn.execute('SELECT id, created, type, bucket, is_tombstone, is_deleted FROM memories'):
                is_del = bool(r['is_tombstone'] or r['is_deleted'])
                is_arch = (not is_del) and (r['bucket'] == 'archive')
                summary['total_created'] += 1
                if is_del:
                    summary['total_deleted'] += 1
                    if r['id'] not in journal_mids_with_state:
                        unlogged_inactive += 1
                elif is_arch:
                    summary['total_archived'] += 1
                    if r['id'] not in journal_mids_with_state:
                        unlogged_inactive += 1
                else:
                    summary['total_active'] += 1
                    t = r['type'] or 'memory'
                    b = r['bucket'] or 'dynamic'
                    summary['by_type'][t] = summary['by_type'].get(t, 0) + 1
                    summary['by_bucket'][b] = summary['by_bucket'].get(b, 0) + 1

                # Historical creation must not disappear even if later archived or deleted
                cdt = _parse_dt(r['created'])
                if cdt:
                    cd = cdt.date()
                    dk = cd.strftime('%Y-%m-%d')
                    t = r['type'] or 'memory'
                    if cd < d_from:
                        before_created += 1
                    elif dk in day_map:
                        day_map[dk]['added'] += 1
                        day_map[dk]['by_type'][t] = day_map[dk]['by_type'].get(t, 0) + 1
                        summary['actual_added'] += 1

        if unlogged_inactive > 0:
            summary['history_incomplete'] = True
            summary['history_incomplete_reason'] = (
                f'有 {unlogged_inactive} 条历史归档或删除记忆缺少写入账本流水，无法精确重建其状态变更时间'
            )

        if 'versions' in tables:
            for vr in conn.execute('SELECT time FROM versions WHERE substr(time, 1, 10) BETWEEN ? AND ?',
                                   (d_from.isoformat(), d_to.isoformat())):
                vdt = _parse_dt(vr['time'])
                if vdt:
                    dk = vdt.date().strftime('%Y-%m-%d')
                    if dk in day_map:
                        day_map[dk]['updated'] += 1
                        summary['actual_updated'] += 1

        if 'events' in tables:
            for er in conn.execute('SELECT event_id, first_at, payload_json FROM events'):
                summary['total_events'] += 1
                p = _json_load(er['payload_json'], {})
                cdt = _parse_dt(
                    er['first_at'] or p.get('first_saved_at') or p.get('first_at')
                    or p.get('created_at') or p.get('occurred_at') or ''
                )
                if cdt:
                    dk = cdt.date().strftime('%Y-%m-%d')
                    if dk in day_map:
                        day_map[dk]['events_created'] += 1
                        summary['events_created'] += 1

        if 'event_ledger' in tables:
            for lr in conn.execute("SELECT at FROM event_ledger WHERE kind IN ('event-op', 'event-update') "
                                   "AND substr(at, 1, 10) BETWEEN ? AND ?", (d_from.isoformat(), d_to.isoformat())):
                ldt = _parse_dt(lr['at'])
                if ldt:
                    dk = ldt.date().strftime('%Y-%m-%d')
                    if dk in day_map:
                        day_map[dk]['events_updated'] += 1
                        summary['events_updated'] += 1

        running_created = before_created
        # Reconstruct active stock from valid ledger deltas; adjust for pre-window unlogged inactive rows
        running_active = before_created + before_active_delta - unlogged_inactive
        for d in days:
            d['net_growth'] = d['added'] + d['restored'] - d['archived'] - d['deleted']
            running_created += d['added']
            running_active += d['net_growth']
            d['cumulative_created'] = max(0, running_created)
            d['cumulative'] = max(0, running_active)
        summary['net_growth'] = (
            summary['actual_added'] + summary['actual_restored']
            - summary['actual_archived'] - summary['actual_deleted']
        )
    finally:
        if connection is None:
            conn.close()

    return {'summary': summary, 'days': days}


def growth_report_data(db, range_key, from_date, to_date, include_details):
    if not include_details or db is None or not db.is_file():
        return growth_statistics(db, range_key, from_date, to_date), []
    with closing(_ro_connect(db)) as db_read:
        db_read.execute('BEGIN DEFERRED')
        data = growth_statistics(db, range_key, from_date, to_date, connection=db_read)
        s = data['summary']
        detail, _ = memory_changes(db, s['from_date'], s['to_date'], connection=db_read)
        return data, detail


def memory_changes(db, start, end, *, connection=None):
    """Read a date range from one consistent ledger snapshot."""
    changes = []
    maintenance_logs = []
    if not start or db is None or not db.is_file():
        return (changes, maintenance_logs)

    conn = connection if connection is not None else _ro_connect(db)
    try:
        if connection is None:
            conn.execute('BEGIN DEFERRED')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        body_col = 'body'
        if 'memories' in tables:
            if 'body' not in {c[1] for c in conn.execute('PRAGMA table_info(memories)')}:
                body_col = 'content'
            for mr in conn.execute(
                    f'SELECT id,title,type,bucket,created,{body_col} AS content FROM memories '
                    'WHERE substr(created, 1, 10) BETWEEN ? AND ?', (start, end)):
                changes.append({
                    'kind': 'added',
                    'kind_label': '新增记忆',
                    'time': mr['created'] or start,
                    'memory_id': mr['id'],
                    'title': mr['title'] or mr['id'],
                    'type': mr['type'] or 'memory',
                    'bucket': mr['bucket'] or 'dynamic',
                    'source': '日常对话',
                    'summary': (mr['content'] or '')[:160],
                    'content': mr['content'] or '',
                })
        if 'versions' in tables:
            versions = _versions_query(conn, id_alias='version_id', where='substr(time, 1, 10) BETWEEN ? AND ?')
            current = (f'm.title AS current_title, m.{body_col} AS current_body'
                       if 'memories' in tables else 'NULL AS current_title, NULL AS current_body')
            join = ' LEFT JOIN memories m ON m.id=v.memory_id' if 'memories' in tables else ''
            for vr in conn.execute(f'SELECT v.*, {current} FROM ({versions}) v{join}', (start, end)):
                mid = vr['memory_id']
                old_txt, new_txt = vr['content'] or '', vr['current_body'] or ''
                diff_lines = compute_line_diff(old_txt, new_txt) if (old_txt or new_txt) else []
                changes.append({
                    'kind': 'updated',
                    'kind_label': '修订记忆',
                    'time': vr['time'] or start,
                    'memory_id': mid,
                    'version_id': vr['version_id'],
                    'title': f"版本修订 · {vr['current_title'] or mid}",
                    'source': '版本修订',
                    'summary': vr['operation_reason'] or '内容修订',
                    'old_content': old_txt,
                    'content': new_txt,
                    'diff': diff_lines,
                    'reason': vr['operation_reason'] or '',
                })
        if 'write_journal' in tables:
            current = 'm.title' if 'memories' in tables else 'NULL'
            join = ' LEFT JOIN memories m ON m.id=j.memory_id' if 'memories' in tables else ''
            for jr in conn.execute(
                    f'SELECT j.*, {current} AS current_title FROM write_journal j{join} '
                    'WHERE substr(j.time, 1, 10) BETWEEN ? AND ?', (start, end)):
                op = (jr['operation'] or '').lower()
                detail = _json_load(jr['detail_json'], {})
                if op in ('maintenance', 'dream', 'noop', 'heartbeat', 'index_sync') or not _is_valid_journal_status(jr['status']):
                    maintenance_logs.append({
                        'time': jr['time'] or start,
                        'operation': jr['operation'],
                        'status': jr['status'],
                        'detail': detail.get('reason') or jr['operation'],
                    })
                else:
                    for change in _state_changes(op, detail):
                        switches = {'restored': '恢复活跃', 'archived': '归档', 'deleted': '删除'}
                        k_label = switches[change]
                        mid = jr['memory_id'] or ''
                        changes.append({
                            'kind': change,
                            'kind_label': k_label,
                            'time': jr['time'] or start,
                            'memory_id': mid,
                            'title': detail.get('title') or jr['current_title'] or mid,
                            'source': detail.get('source') or '写入账本',
                            'summary': detail.get('reason') or f"状态变更 ({k_label})",
                            'reason': detail.get('reason') or '',
                        })
        if 'events' in tables:
            columns = {row[1] for row in conn.execute('PRAGMA table_info(events)')}
            story = 'story' if 'story' in columns else 'NULL'
            for er in conn.execute("SELECT event_id,title,first_at,"
                                   "CASE WHEN json_valid(payload_json) THEN payload_json END,"
                                   f"{story} FROM events"):
                p = event_payload(er[3], er[4])
                cat = str(
                    er['first_at'] or p.get('first_saved_at') or p.get('first_at')
                    or p.get('created_at') or p.get('occurred_at') or ''
                )
                if start <= cat[:10] <= end:
                    changes.append({
                        'kind': 'event_created',
                        'kind_label': '新建事件',
                        'time': cat,
                        'event_id': er['event_id'],
                        'title': er['title'] or er['event_id'],
                        'source': '共同经历',
                        'summary': p.get('summary') or '新建事件记录',
                        'content': p.get('story') or p.get('summary') or '',
                        'reason': '事件创建',
                    })
        if 'event_ledger' in tables:
            for lr in conn.execute("SELECT at, kind, event_id, stage_id, payload_json FROM event_ledger WHERE substr(at, 1, 10) BETWEEN ? AND ? AND kind IN ('event-op', 'event-update')", (start, end)):
                p = _json_load(lr['payload_json'], {})
                changes.append({
                    'kind': 'event_updated',
                    'kind_label': '事件更新',
                    'time': lr['at'] or start,
                    'event_id': lr['event_id'] or '',
                    'stage_id': lr['stage_id'] or '',
                    'title': p.get('title') or lr['event_id'] or '共同经历更新',
                    'source': '事件账本',
                    'summary': p.get('summary') or p.get('note') or '事件阶段或故事更新',
                    'content': p.get('story') or p.get('summary') or '',
                    'reason': p.get('action') or lr['kind'],
                })
        changes.sort(key=lambda x: x.get('time', ''), reverse=True)
    finally:
        if connection is None:
            conn.close()

    return (changes, maintenance_logs)
