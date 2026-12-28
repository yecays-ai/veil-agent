"""Read-only Brain history from a consistent SQLite snapshot."""
import difflib
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta

from veil.brain.storage.brain_events import event_columns
from veil.brain.storage.brain_read import connect_readonly, version_columns
from veil.brain.storage.primitives import json_load as _json_load
from veil.brain.storage.primitives import record_wall_time


def _columns(db, table):
    return {row[1] for row in db.execute(f'PRAGMA table_info({table})')}


def compute_line_diff(old_text, new_text):
    return list(difflib.unified_diff((old_text or '').splitlines(), (new_text or '').splitlines(),
                                    fromfile='旧版本', tofile='当前版本', lineterm='', n=2))


def _bounds(period, start, end, today):
    if period == 'custom' and start and end:
        try:
            lo, hi = sorted(datetime.strptime(v[:10], '%Y-%m-%d').date() for v in (start, end))
        except ValueError as exc:
            raise ValueError('日期格式无效，应为 YYYY-MM-DD。') from exc
        if (hi - lo).days >= 366:
            raise ValueError('自定义日期范围不能超过 366 天。')
        return lo, hi
    return today - timedelta(days={'today': 0, '30d': 29}.get(period, 6)), today


_STATES = dict(restored='恢复活跃', archived='归档', deleted='删除')
_ALIASES = dict(restore='restored', unarchive='restored', archive='archived', archived='archived',
                merge='archived', delete='deleted', hard_delete='deleted', tombstone='deleted')
_FAILED = {'failed', 'error', 'aborted', 'rolled_back', 'pending', 'rejected'}
_MAINTENANCE = {'maintenance', 'dream', 'noop', 'heartbeat', 'index_sync'}
_COUNTS = ('added', 'updated', 'archived', 'restored', 'deleted', 'other_state', 'events_created', 'events_updated')


def _movement(op, info):
    if op != 'state':
        return [_ALIASES[op]] if op in _ALIASES else []
    info = _json_load(info, {})
    archive, delete = info.get('archived'), info.get('deleted')
    out = ['archived'] if archive is True else ['restored'] if archive is False else []
    if delete is True:
        out.append('deleted')
    elif delete is False and 'restored' not in out:
        out.append('restored')
    return out


def _day(stamp):
    date = record_wall_time(stamp)
    return date.date() if date else None


@contextmanager
def _snapshot(path, connection):
    with (closing(connect_readonly(path)) if connection is None else nullcontext(connection)) as db:
        if connection is None:
            db.execute('BEGIN DEFERRED')
        yield db, {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _dated(table, column, fields, bounds, condition=''):
    return (f'SELECT {fields} FROM {table} WHERE substr({column}, 1, 10) BETWEEN ? AND ?' + condition, bounds)


def _events(db, tables, body=False):
    col = event_columns(db, _columns(db, 'events'), has_meta='meta' in tables)
    fields = ','.join(col(k) for k in ('first_at', 'created_at', 'title', 'story')[:4 if body else 2])
    for row in db.execute(f'SELECT event_id,{fields},payload_json FROM events'):
        payload = _json_load(row[-1], {})
        stamp = row[1] or payload.get('first_saved_at') or row[2] or payload.get('occurred_at') or ''
        yield row, stamp, payload


def _journals(db, tables, bounds=None):
    select = 'SELECT j.time,j.operation,j.memory_id,j.detail_json,j.status'
    if bounds is None:
        query, args = select + ' FROM write_journal j ORDER BY j.seq', ()
    else:
        columns, join = ('m.title', ' LEFT JOIN memories m ON m.id=j.memory_id') if 'memories' in tables else ('NULL', '')
        query = f'{select}, {columns} AS current_title FROM write_journal j{join} WHERE substr(j.time,1,10) BETWEEN ? AND ?'
        args = bounds
    for row in db.execute(query, args):
        yield row, str(row['status'] or '').strip().lower() not in _FAILED


def _event_updates(db, bounds, fields):
    return db.execute(*_dated('event_ledger', 'at', fields, bounds,
                             " AND kind IN ('event-op','event-update')"))


def growth_window(growth, limit=None):
    """Project a shorter interval without repeating the full memory and journal reads."""
    days = growth['days'] if limit is None else growth['days'][-limit:]
    summary = {**growth['summary'], 'from_date': days[0]['date'], 'to_date': days[-1]['date']}
    for key in _COUNTS[:5]:
        summary[f'actual_{key}'] = sum(row[key] for row in days)
    for key in ('events_created', 'events_updated', 'net_growth'):
        summary[key] = sum(row[key] for row in days)
    return {'summary': summary, 'days': days}


def growth_statistics(db, range_key='7d', from_date='', to_date='', *, connection=None, overview_counts=None):
    today = datetime.now().date()
    lo, hi = _bounds(range_key, from_date, to_date, today)
    bounds = lo.isoformat(), hi.isoformat()
    stats = {}
    for i in range((hi - lo).days + 1):
        day = lo + timedelta(days=i)
        key = day.strftime('%Y-%m-%d')
        stats[day] = dict(date=key, label='今天' if day == today else key[5:].replace('-', '/'),
                         **dict.fromkeys(_COUNTS, 0), net_growth=0, cumulative=0, cumulative_created=0, by_type={})
    stamp = datetime.now().isoformat(timespec='seconds')
    counts, kinds, buckets = Counter(), Counter(), Counter()
    day_kinds = defaultdict(Counter)
    pre_delta = pre_created = unlogged = 0
    history = set()

    if db is not None and db.is_file():
        with _snapshot(db, connection) as (con, tables):
            if overview_counts is not None and 'tombstones' in tables:
                overview_counts['tombstones'] = con.execute('SELECT COUNT(*) FROM tombstones').fetchone()[0]
            if 'write_journal' in tables:
                for row, valid in _journals(con, tables):
                    op = (row['operation'] or '').strip().lower()
                    if not valid or (op != 'state' and op not in _ALIASES):
                        continue
                    day = _day(row['time'])
                    if not day:
                        continue
                    moves = _movement(op, row['detail_json'])
                    if moves and row['memory_id']:
                        history.add(row['memory_id'])
                    for change in moves:
                        if day < lo:
                            pre_delta += 1 if change == 'restored' else -1
                        elif day in stats:
                            stats[day][change] += 1
                    if op == 'state' and not moves and day in stats:
                        stats[day]['other_state'] += 1
            if 'memories' in tables:
                extra = ',pinned IS TRUE AS pinned,vector_state' if overview_counts is not None else ''
                for row in con.execute(f'SELECT id,created,type,bucket,is_tombstone,is_deleted{extra} FROM memories'):
                    key, time, kind, bucket, tombstone, deleted = row[:6]
                    status = 'deleted' if tombstone or deleted else 'archived' if bucket == 'archive' else 'active'
                    counts[status] += 1
                    kind = kind or 'memory'
                    if status == 'active':
                        kinds[kind] += 1
                        buckets[bucket or 'dynamic'] += 1
                        if overview_counts is not None:
                            overview_counts['pinned'] += bool(row['pinned'])
                            overview_counts['pending_vector'] += (row['vector_state'] or 'ready') != 'ready'
                    elif key not in history:
                        unlogged += 1
                    day = _day(time)
                    if day and day < lo:
                        pre_created += 1
                    elif day in stats:
                        stats[day]['added'] += 1
                        day_kinds[day][kind] += 1
            if 'events' in tables:
                for _, time, event in _events(con, tables):
                    counts['events'] += 1
                    if overview_counts is not None:
                        overview_counts['events_pending_story'] += bool(event.get('story_pending'))
                        overview_counts['events_pending_review'] += bool(event.get('pending_review'))
                    if (day := _day(time)) in stats:
                        stats[day]['events_created'] += 1
            sources = {'versions': ('updated', lambda: con.execute(*_dated('versions', 'time', 'time', bounds))),
                       'event_ledger': ('events_updated', lambda: _event_updates(con, bounds, 'at'))}
            for table, (kind, rows) in sources.items():
                if table in tables:
                    for time, in rows():
                        if (day := _day(time)) in stats:
                            stats[day][kind] += 1

    stock, total = pre_created + pre_delta - unlogged, pre_created
    for day, row in stats.items():
        net = row['added'] + row['restored'] - row['archived'] - row['deleted']
        stock, total = stock + net, total + row['added']
        row.update(net_growth=net, cumulative=max(0, stock), cumulative_created=max(0, total),
                   by_type=dict(day_kinds[day]))
    days = list(stats.values())
    summary = dict(total_created=counts['active'] + counts['archived'] + counts['deleted'],
                   **{f'total_{k}': counts[k] for k in ('active', 'archived', 'deleted', 'events')},
                   history_incomplete=bool(unlogged),
                   history_incomplete_reason=(
                       f'有 {unlogged} 条历史归档或删除记忆缺少写入账本流水，无法精确重建其状态变更时间'
                       if unlogged else ''), by_type=dict(kinds), by_bucket=dict(buckets),
                   last_updated_at=stamp)
    return growth_window({'summary': summary, 'days': days})


def growth_report_data(db, range_key, from_date, to_date, include_details):
    if not include_details or db is None or not db.is_file():
        return growth_statistics(db, range_key, from_date, to_date), []
    with closing(connect_readonly(db)) as con:
        con.execute('BEGIN DEFERRED')
        history = growth_statistics(db, range_key, from_date, to_date, connection=con)
        summary = history['summary']
        records, _ = memory_changes(db, summary['from_date'], summary['to_date'], connection=con)
        return history, records


def _card(kind, label, time, title, source, summary, **fields):
    return {'kind': kind, 'kind_label': label, 'time': time, 'title': title,
            'source': source, 'summary': summary, **fields}


def memory_changes(db, start, end, *, connection=None):
    records, maintenance = [], []
    if not start or db is None or not db.is_file():
        return records, maintenance

    bounds = start, end
    with _snapshot(db, connection) as (con, tables):
        if 'memories' in tables:
            body = 'body' if 'body' in _columns(con, 'memories') else 'content'
            for mid, title, kind, bucket, time, content in con.execute(
                    *_dated('memories', 'created', f'id,title,type,bucket,created,{body}', bounds)):
                text = content or ''
                records.append(_card('added', '新增记忆', time or start, title or mid, '日常对话', text[:160],
                                     memory_id=mid, type=kind or 'memory', bucket=bucket or 'dynamic', content=text))
        if 'versions' in tables:
            key, text = version_columns(con)
            current = (f'm.title, m.{body}' if 'memories' in tables else 'NULL, NULL')
            join = ' LEFT JOIN memories m ON m.id=v.memory_id' if 'memories' in tables else ''
            for vid, mid, time, reason, old, title, new in con.execute(
                    f'SELECT v.{key},v.memory_id,v.time,v.operation_reason,v.{text},{current} '
                    f'FROM versions v{join} WHERE substr(v.time,1,10) BETWEEN ? AND ?', bounds):
                records.append(_card('updated', '修订记忆', time or start, f'版本修订 · {title or mid}', '版本修订',
                                     reason or '内容修订', memory_id=mid, version_id=vid, old_content=old or '',
                                     content=new or '', diff=compute_line_diff(old, new), reason=reason or ''))
        if 'write_journal' in tables:
            for row, valid in _journals(con, tables, bounds):
                info = _json_load(row['detail_json'], {})
                op, time = (row['operation'] or '').lower(), row['time'] or start
                reason, mid = info.get('reason'), row['memory_id'] or ''
                if op in _MAINTENANCE or not valid:
                    maintenance.append(dict(time=time, operation=row['operation'], status=row['status'],
                                            detail=reason or row['operation']))
                else:
                    for change in _movement(op, info):
                        label = _STATES[change]
                        records.append(_card(change, label, time, info.get('title') or row['current_title'] or mid,
                                             info.get('source') or '写入账本', reason or f'状态变更 ({label})',
                                             memory_id=mid, reason=reason or ''))
        if 'events' in tables:
            for (eid, _, _, title, story, _), time, info in _events(con, tables, body=True):
                time = str(time)
                if start <= time[:10] <= end:
                    text = info.get('summary')
                    records.append(_card('event_created', '新建事件', time, title or eid, '共同经历',
                                         text or '新建事件记录', event_id=eid,
                                         content=story or text or '', reason='事件创建'))
        if 'event_ledger' in tables:
            for time, kind, eid, sid, raw in _event_updates(con, bounds, 'at,kind,event_id,stage_id,payload_json'):
                info = _json_load(raw, {})
                records.append(_card('event_updated', '事件更新', time or start,
                                     info.get('title') or eid or '共同经历更新', '事件账本',
                                     info.get('summary') or info.get('note') or '事件阶段或故事更新',
                                     event_id=eid or '', stage_id=sid or '', content=info.get('story') or info.get('summary') or '',
                                     reason=info.get('action') or kind))
    records.sort(key=lambda row: row['time'], reverse=True)
    return records, maintenance
