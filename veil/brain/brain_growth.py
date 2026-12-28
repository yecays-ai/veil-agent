"""Read-only Brain history from a consistent SQLite snapshot."""
import difflib
from collections import Counter, defaultdict
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta

from veil.brain.storage.brain_events import event_columns
from veil.brain.storage.brain_read import (
    BrainRead,
    query_recent_activity,
    version_snapshots,
)
from veil.brain.storage.primitives import json_load as _json_load
from veil.brain.storage.primitives import record_wall_time


def _columns(db, table):
    return {row[1] for row in db.execute(f'PRAGMA table_info({table})')}


def compute_line_diff(old_text, new_text, *, target='当前版本'):
    return list(difflib.unified_diff((old_text or '').splitlines(), (new_text or '').splitlines(),
                                    fromfile='旧版本', tofile=target, lineterm='', n=2))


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
def _snapshot(path):
    if path is None or not path.is_file():
        yield None, set()
        return
    with BrainRead(path) as reader:
        db = reader.connection
        db.execute('BEGIN DEFERRED')
        yield db, {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _dated(table, column, fields, bounds, condition=''):
    return (f'SELECT {fields} FROM {table} WHERE substr({column}, 1, 10) BETWEEN ? AND ?' + condition, bounds)


def _events(db, tables, body=False):
    columns = _columns(db, 'events')
    col = event_columns(db, columns, has_meta='meta' in tables)
    fields = ','.join(col(k) for k in ('first_at', 'created_at', 'title', 'story')[:4 if body else 2])
    payload_field = 'payload_json' if 'payload_json' in columns else 'NULL'
    for row in db.execute(f'SELECT event_id,{fields},{payload_field} FROM events'):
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


def _growth_statistics(con, tables, range_key, from_date='', to_date=''):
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
        columns = _columns(con, 'memories')
        pin = 'pinned IS TRUE' if 'pinned' in columns else '0'
        vector = 'vector_state' if 'vector_state' in columns else 'NULL'
        rows = con.execute(f'SELECT id,created,type,bucket,is_tombstone,is_deleted,{pin},{vector} FROM memories')
        for key, time, kind, bucket, tombstone, deleted, pinned, vector_state in rows:
            status = 'deleted' if tombstone or deleted else 'archived' if bucket == 'archive' else 'active'
            counts[status] += 1
            kind = kind or 'memory'
            if status == 'active':
                kinds[kind] += 1
                buckets[bucket or 'dynamic'] += 1
                counts['pinned'] += pinned
                counts['pending_vector'] += (vector_state or 'ready') != 'ready'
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
            counts['events_pending_story'] += bool(event.get('story_pending'))
            counts['events_pending_review'] += bool(event.get('pending_review'))
            if (day := _day(time)) in stats:
                stats[day]['events_created'] += 1
    if 'versions' in tables:
        for time, in con.execute(*_dated('versions', 'time', 'time', bounds)):
            if (day := _day(time)) in stats:
                stats[day]['updated'] += 1
    if 'event_ledger' in tables:
        for time, in _event_updates(con, bounds, 'at'):
            if (day := _day(time)) in stats:
                stats[day]['events_updated'] += 1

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
    return counts, {'summary': summary, 'days': days}


def overview_data(db):
    with _snapshot(db) as (con, tables):
        counts, growth = _growth_statistics(con, tables, '30d')
        if 'tombstones' in tables:
            counts['tombstones'] = con.execute('SELECT COUNT(*) FROM tombstones').fetchone()[0]
        return counts, query_recent_activity(con, tables), growth


def growth_report_data(db, range_key, from_date, to_date, include_details=False):
    with _snapshot(db) as snapshot:
        _, growth = _growth_statistics(*snapshot, range_key, from_date, to_date)
        history = growth_window(growth)
        if not include_details:
            return history, []
        summary = history['summary']
        records, _ = memory_changes(db, summary['from_date'], summary['to_date'], snapshot=snapshot)
        return history, records


def _card(kind, label, time, title, source, summary, **fields):
    return {'kind': kind, 'kind_label': label, 'time': time, 'title': title,
            'source': source, 'summary': summary, **fields}


def memory_changes(db, start, end, *, snapshot=None):
    records, maintenance = [], []
    if not start:
        return records, maintenance

    bounds = start, end
    with (nullcontext(snapshot) if snapshot else _snapshot(db)) as (con, tables):
        # Walk backward from the live card. A later edit holds the previous edit's result,
        # even when that later edit falls outside the requested report window.
        original, event_original = {}, {}
        body = 'body' if 'body' in _columns(con, 'memories') else 'content'
        if 'versions' in tables:
            if 'memories' in tables:
                original = {mid: (title, text) for mid, title, text in con.execute(
                    f'SELECT id,title,{body} FROM memories WHERE id IN '
                    '(SELECT memory_id FROM versions WHERE substr(time,1,10)>=?)', (start,))}
            for version in version_snapshots(con, since=start):
                mid, old, time = version['memory_id'], version['body'], version['time']
                title, new = original.get(mid, ('', ''))
                original[mid] = version['title'] or title, old
                if eid := version['event_id']:
                    event_original[eid] = original[mid]
                if str(time)[:10] <= end:
                    records.append(_card('updated', '修订记忆', time, f'版本修订 · {title or mid}', '版本修订',
                                         version['reason'] or '内容修订', memory_id=mid, version_id=version['id'], old_content=old,
                                         content=new or '', diff=compute_line_diff(old, new, target='修改后'), reason=version['reason'] or ''))
        if 'memories' in tables:
            for mid, title, kind, bucket, time, content in con.execute(
                    *_dated('memories', 'created', f'id,title,type,bucket,created,{body}', bounds)):
                title, text = original.get(mid, (title, content or ''))
                records.append(_card('added', '新增记忆', time or start, title or mid, '日常对话', text[:160],
                                     memory_id=mid, type=kind or 'memory', bucket=bucket or 'dynamic', content=text))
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
                    title, story = event_original.get(eid, (title, story))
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
