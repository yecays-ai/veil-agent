"""Role-local daily measurements. The mobile gateway writes, the Hub and phone share queries."""

import calendar
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean

from veil.life.phone_health import instant, number, structured_sleep

DB_NAME = 'life-metrics.db'
NAMES = {'sleep': '睡眠', 'steps': '步数', 'heart': '心率', 'usage': '使用情况'}
TOPICS = {**{v: k for k, v in NAMES.items()}, '屏幕使用时间': 'usage', 'App': 'usage', **{k: k for k in NAMES}}
UNITS = {'sleep': 's', 'heart': 'bpm', 'steps': 'count', 'usage': 's'}
DAY = timedelta(days=1)


def day_of(text):
    if not isinstance(text, str) or not re.fullmatch(r'\d{4}-\d\d-\d\d', text):
        raise ValueError('日期请用 YYYY-MM-DD')
    d = date.fromisoformat(text)
    if not 1900 <= d.year <= 9998:
        raise ValueError('日期超出范围')
    return d


@contextmanager
def database(root, *, write=False):
    path = Path(root) / DB_NAME
    if not write and not path.is_file():
        yield None
        return
    try:
        db = sqlite3.connect(path, timeout=5)
    except sqlite3.Error as exc:
        raise OSError('无法打开生活数据') from exc
    db.row_factory = sqlite3.Row
    try:
        with db:
            if write:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)')
                db.execute("""CREATE TABLE IF NOT EXISTS daily (
                    metric TEXT, day TEXT, source TEXT, version REAL, observed TEXT, received REAL,
                    complete INTEGER, body TEXT, segments TEXT, PRIMARY KEY(metric,day,source))""")
                db.execute('CREATE TABLE IF NOT EXISTS excluded (metric TEXT, day TEXT, PRIMARY KEY(metric,day))')
            else:
                db.execute('BEGIN')
            yield db
    except sqlite3.Error as exc:
        raise OSError('生活数据读写失败') from exc
    finally:
        db.close()


def get(db, key, default=None):
    if db is not None and (row := db.execute('SELECT value FROM settings WHERE name=?', (key,)).fetchone()):
        return json.loads(row[0])
    return default


def save(db, key, value):
    db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, json.dumps(value, ensure_ascii=False)))


def prefs(db):
    return {'enabled': [], 'paused': False, 'care': False, 'apps': False, 'sources': {}, **get(db, 'prefs', {})}


def paused(root):
    with database(root) as db:
        return prefs(db)['paused']


def prune(root, today):
    if (root / DB_NAME).is_file():
        with database(root, write=True) as db:
            db.execute('UPDATE daily SET segments=NULL WHERE segments IS NOT NULL AND day<?', (str(today - 6 * DAY),))


def normalize(row, now):
    if not isinstance(row, dict) or not row.keys() <= {
        'metric',
        'day',
        'source',
        'observed_at',
        'unit',
        'complete',
        'value',
        'deleted',
    }:
        raise ValueError('指标字段有误')
    kind, source = row.get('metric'), row.get('source')
    if (
        kind not in ('steps', 'heart', 'sleep')
        or not isinstance(source, str)
        or source == 'legacy'
        or not re.fullmatch('[A-Za-z0-9_.-]{1,48}', source)
        or row.get('unit') != UNITS[kind]
    ):
        raise ValueError('指标、单位或来源不正确')
    day, observed = day_of(row.get('day')), instant(row.get('observed_at'))
    complete = row.get('complete')
    if observed.year > 9998 or day > observed.date() or observed.timestamp() > now + 60 or type(complete) is not bool:
        raise ValueError('日期、采集时间或完整标记错误')
    if type(row.get('deleted', False)) is not bool:
        raise ValueError('删除标记错误')
    value = row.get('value')
    if row.get('deleted'):
        if value is not None:
            raise ValueError('删除不能携带数据')
        body = None
    elif kind == 'sleep':
        body = structured_sleep(value, day, observed)
        complete = complete and 'incomplete' not in body
    elif kind == 'steps':
        if type(value) is not int or value < 0 or value > 10000000:
            raise ValueError('步数需要非负整数')
        body = {'count': value}
    else:
        if not isinstance(value, dict) or not value or not value.keys() <= {'min', 'max', 'avg', 'latest', 'count'}:
            raise ValueError('心率请传日统计或最近一次测量')
        body = {k: number(v, ceiling=1000 if k != 'count' else 10000000, allow_zero=False) for k, v in value.items()}
        if 'count' in value and type(value['count']) is not int:
            raise ValueError('心率样本数需要整数')
        if not ('latest' in value or {'min', 'max'} <= value.keys()) or ('min' in value) != ('max' in value):
            raise ValueError('心率需要最近值或完整范围')
        if 'min' in value and not value['min'] <= value.get('avg', value['min']) <= value['max']:
            raise ValueError('心率范围错误')
    if kind in ('steps', 'heart'):
        complete = complete and day < observed.date() and (kind == 'steps' or body is None or 'min' in body)
    return kind, day.isoformat(), source, observed, complete, body


def upsert(db, kind, day, source, observed, complete, body, now):
    if db.execute('SELECT 1 FROM excluded WHERE metric=? AND day=?', (kind, day)).fetchone():
        return 'excluded'
    previous = db.execute('SELECT * FROM daily WHERE metric=? AND day=? AND source=?', (kind, day, source)).fetchone()
    version = observed.timestamp()
    segments = body.pop('segments', None) if body else None
    if day < str(datetime.fromtimestamp(now).date() - 6 * DAY):
        segments = None
    content = json.dumps(body, ensure_ascii=False, sort_keys=True) if body is not None else None
    if previous and kind != 'usage':
        if version < previous['version']:
            return 'older'
        if version == previous['version']:
            if (
                content == previous['body']
                and complete == previous['complete']
                and (segments is None or json.dumps(segments) == previous['segments'])
            ):
                return 'duplicate'
            raise ValueError(f'{day} 同一采集版本内容不同')
        if body is not None and previous['complete'] and not complete:
            return 'partial'
    if previous and kind == 'usage' and previous['complete'] == complete and previous['body'] == content:
        return 'duplicate'
    if source != 'legacy':
        db.execute("DELETE FROM daily WHERE metric=? AND day=? AND source='legacy'", (kind, day))
    db.execute(
        'INSERT OR REPLACE INTO daily VALUES (?,?,?,?,?,?,?,?,?)',
        (
            kind,
            day,
            source,
            version,
            observed.isoformat(),
            now,
            complete,
            content,
            json.dumps(segments) if segments else None,
        ),
    )
    return 'updated' if previous else 'added'


def ingest(root, rows, now):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 128:
        raise ValueError('需要 1–128 项指标')
    with database(root, write=True) as db:
        settings = prefs(db)
        result = []
        for i, item in enumerate(rows):
            try:
                kind, day, source, observed, complete, body = normalize(item, now)
                if settings['paused'] or kind not in settings['enabled']:
                    raise ValueError('请在足迹中开启该指标的长期保存')
                if day < settings.get('from', {}).get(kind, ''):
                    outcome = 'excluded'
                else:
                    outcome = upsert(db, kind, day, source, observed, complete, body, now)
                result.append(dict(metric=kind, day=day, status=outcome, complete=bool(complete and body)))
            except (ValueError, OverflowError) as exc:
                raise ValueError(f'第 {i + 1} 项 {exc}') from exc
        if any(r['metric'] == 'sleep' and r['status'] in ('added', 'updated') for r in result):
            from veil.life.life_care import evaluate

            evaluate(db, datetime.fromtimestamp(now).astimezone())
        save(db, 'last_sync', now)
        save(db, 'last_error', None)
    return {'ok': True, 'items': result}


def sync_plan(root, request, today):
    """Report-key response contains only dates still needed for this upload stream."""
    if not isinstance(request, dict) or not isinstance(request.get('source'), str):
        raise ValueError('需要同步来源')
    kind, source = request.get('metric'), request['source']
    start = day_of(request.get('date_from', str(today - 29 * DAY)))
    end = day_of(request.get('date_to', str(today)))
    if end > today or start > end or (end - start).days > 365:
        raise ValueError('请分年补录')
    with database(root) as db:
        s = prefs(db)
        if s['paused'] or kind not in s['enabled'] or kind == 'usage':
            raise ValueError('未开启该指标')
        done = {
            row[0]
            for row in db.execute(
                'SELECT day FROM daily WHERE metric=? AND source=? AND day BETWEEN ? AND ? AND (complete OR body IS NULL)',
                (kind, source, str(start), str(end)),
            )
        }
        blocked = {row[0] for row in db.execute('SELECT day FROM excluded WHERE metric=?', (kind,))}
        days = [str(start + i * DAY) for i in range((end - start).days + 1)]
        return {
            'dates': [
                d
                for d in days
                if d not in blocked
                and d >= s.get('from', {}).get(kind, '')
                and (d not in done or d >= str(today - 2 * DAY))
            ]
        }


def records(db, kind, start, end, settings):
    rows = {}
    if db is None:
        return rows
    chosen = settings['sources'].get(kind)
    for row in db.execute(
        """SELECT * FROM daily WHERE metric=? AND day BETWEEN ? AND ?
                             AND body IS NOT NULL ORDER BY day,source""",
        (kind, str(start), str(end)),
    ):
        day, source = row['day'], row['source']
        if chosen and source != chosen and day >= settings.get('source_since', {}).get(kind, ''):
            continue
        if day in rows:
            rows[day] = dict(day=day, complete=False, incomplete='来源冲突', sources=rows[day]['sources'] + [source])
        else:
            rows[day] = dict(
                day=day,
                complete=bool(row['complete']),
                sources=[source],
                observed_at=row['observed'],
                **json.loads(row['body']),
            )
    return rows


def period_bounds(args, today):
    period = args.get('period')
    if 'date_from' in args or 'date_to' in args:
        if 'period' in args:
            raise ValueError('日期范围与 period 不能同时使用')
        start, end = day_of(args.get('date_from')), day_of(args.get('date_to'))
        if start > end or end > today:
            raise ValueError('开始日期不能晚于结束日期，不能查询未来')
    elif period in ('this_week', 'last_week'):
        start = today - today.weekday() * DAY
        if period == 'last_week':
            start -= 7 * DAY
        end = min(today, start + 6 * DAY)
        return start, end, start - 7 * DAY, end - 7 * DAY
    elif period in ('this_month', 'last_month'):
        start, end = today.replace(day=1), today
        if period == 'last_month':
            end = start - DAY
            start = end.replace(day=1)
        prior_end = start - DAY
        if period == 'this_month' and end.day < calendar.monthrange(end.year, end.month)[1]:
            prior_end = prior_end.replace(day=min(end.day, prior_end.day))
        return start, end, prior_end.replace(day=1), prior_end
    elif period in (None, '7d', '30d'):
        end = today
        start = end - (29 if period == '30d' else 6) * DAY
    else:
        raise ValueError('不支持的统计区间')
    return start, end, start - (end - start) - DAY, start - DAY


def goal_for(settings, day):
    return next((g['seconds'] for g in reversed(settings.get('goals', [])) if g['since'] <= day), None)


def as_clock(minutes):
    hour, minute = divmod(round(minutes) % 1440, 60)
    return f'{hour:02d}:{minute:02d}'


def bedtime(row):
    start = datetime.fromisoformat(row['start'])
    return (start.hour * 60 + start.minute - 720) % 1440 + 720


def aggregate(rows, kind, start, end, settings, app=None):
    valid = [v for v in rows.values() if v['complete']]
    dates = {r['day'] for r in valid}
    span = (end - start).days + 1
    missing = [str(start + i * DAY) for i in range(span) if str(start + i * DAY) not in dates]
    result = dict(
        start=str(start),
        end=str(end),
        days=span,
        valid=len(valid),
        unit=UNITS[kind],
        missing=missing[:31],
        missing_count=len(missing),
        sources=sorted({s for r in rows.values() for s in r['sources']}),
        latest=max((r['observed_at'] for r in rows.values() if 'observed_at' in r), key=instant, default=None),
    )
    if not valid:
        return result
    if kind == 'sleep':
        times = [bedtime(r) for r in valid]
        goals = [(r, goal_for(settings, r['day'])) for r in valid]
        streak = 0
        for i in range(span):
            day = str(end - i * DAY)
            if day not in dates or rows[day]['seconds'] >= (goal_for(settings, day) or 0):
                break
            streak += 1
        result.update(
            mean_seconds=round(mean(r['seconds'] for r in valid)),
            total_seconds=sum(r['seconds'] for r in valid),
            mean_bedtime=as_clock(mean(times)) if max(times) - min(times) < 720 else None,
            goal_seconds=goal_for(settings, str(end)),
            goal_nights=sum(bool(g) for _, g in goals),
            below=sum(r['seconds'] < g for r, g in goals if g),
            streak=streak,
        )
    if kind == 'steps':
        result.update(total=sum(r['count'] for r in valid), mean=round(mean(r['count'] for r in valid), 1))
    if kind == 'heart':
        result.update(min=min(r['min'] for r in valid), max=max(r['max'] for r in valid))
        if all('avg' in r and 'count' in r for r in valid):
            result['avg'] = round(sum(r['avg'] * r['count'] for r in valid) / sum(r['count'] for r in valid), 1)
    if kind == 'usage':
        result.update(
            veil_seconds=sum(r['veil_seconds'] for r in valid),
            chat_seconds=sum(r['chat_seconds'] for r in valid),
            recorded_seconds=sum(r['recorded_seconds'] for r in valid),
            basis='仅已记录的完整区间，非系统屏幕时间',
        )
        if app:
            found = [a for r in valid for a in r.get('apps', []) if a['name'] == app]
            result['app'] = dict(
                name=app,
                days=len(found),
                opens=sum(a['opens'] for a in found),
                seconds=sum(a['seconds'] or 0 for a in found) if any(a['seconds'] is not None for a in found) else None,
            )
    return result


def summary(root, args, today, *, mobile=False):
    topic = args.get('topic')
    if not isinstance(topic, str) or topic not in TOPICS:
        raise ValueError('请选择睡眠、心率、步数或使用情况')
    kind = TOPICS[topic]
    app = args.get('app')
    if app and (kind != 'usage' or not isinstance(app, str) or len(app) > 48):
        raise ValueError('仅使用情况可以指定 App')
    start, end, before, until = period_bounds(args, today)
    limit, offset = args.get('limit', 7), args.get('offset', 0)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError('分页无效')
    with database(root) as db:
        settings = prefs(db)
        rows = records(db, kind, start, end, settings)
        if not settings['apps'] and kind == 'usage':
            for row in rows.values():
                row.pop('apps', None)
        current = aggregate(rows, kind, start, end, settings, app)
        prev = records(db, kind, before, until, settings)
        prior = aggregate(prev, kind, before, until, settings, app if settings['apps'] else None)
        out = dict(metric=kind, current=current, previous=prior)
        compare = args.get('compare')
        if compare is not None:
            if kind != 'sleep' or compare not in ('usage', 'steps', '使用情况', '步数'):
                raise ValueError('睡眠可对照步数或使用情况')
            other = TOPICS[compare]
            # Compare sleep ending on day D with activity before sleep, not after waking.
            values = records(db, other, start - DAY, end - DAY, settings)
            pairs = []
            for day, row in rows.items():
                prior_day = str(day_of(day) - DAY)
                value = values.get(prior_day)
                if row['complete'] and value and value['complete']:
                    pairs.append(
                        [day, row['seconds'], prior_day, value['count' if other == 'steps' else 'recorded_seconds']]
                    )
            pairs.reverse()
            cut = mean(v[1] for v in pairs) if pairs else 0
            groups = [[v[3] for v in pairs if (v[1] < cut) == flag] for flag in (True, False)]
            out['overlap'] = dict(
                metric=other,
                unit=UNITS[other],
                count=len(pairs),
                basis='醒来日、睡眠秒、前一日、前一日值。按重合夜平均睡眠分组，不能证明因果',
                pairs=pairs[offset : offset + limit],
                shorter_mean=mean(groups[0]) if groups[0] else None,
                other_mean=mean(groups[1]) if groups[1] else None,
            )
        if kind == 'sleep' and db is not None and start == end and start >= today - 6 * DAY:
            row = rows.get(str(start))
            if row and len(row['sources']) == 1:
                detail = db.execute(
                    "SELECT segments FROM daily WHERE metric='sleep' AND day=? AND source=?",
                    (str(start), row['sources'][0]),
                ).fetchone()
                if detail and detail[0]:
                    row['segments'] = json.loads(detail[0])
        if mobile or 'limit' in args or 'offset' in args or start == end:
            series = list(reversed(rows.values()))
            out['rows'] = series[offset : offset + limit]
            if offset + limit < len(series):
                out['next_offset'] = offset + limit
        return out


def record_usage(root, day, stats, now, final):
    with database(root, write=True) as db:
        settings = prefs(db)
        if settings['paused'] or 'usage' not in settings['enabled'] or day < settings.get('from', {}).get('usage', ''):
            return
        body = dict(
            veil_seconds=stats['veil_seconds'],
            chat_seconds=stats['chat_seconds'],
            veil_opens=stats['veil_opens'],
            recorded_seconds=stats['recorded_seconds'],
        )
        if settings['apps']:
            body['apps'] = stats['apps']
        upsert(
            db,
            'usage',
            day,
            'footprints',
            datetime.fromtimestamp(now).astimezone(),
            final and bool(body['recorded_seconds']),
            body,
            now,
        )


def configure(db, body, today):
    s = prefs(db)
    action = body['action']
    kind = body.get('metric')
    if action == 'metrics_settings':
        for key in ('care', 'paused', 'apps'):
            if key in body:
                if type(body[key]) is not bool:
                    raise ValueError('开关需要布尔值')
                s[key] = body[key]
        if 'enabled' in body:
            keys = body['enabled']
            if not isinstance(keys, list) or any(not isinstance(k, str) or k not in NAMES for k in keys):
                raise ValueError('请选择有效指标')
            if 'usage' in keys and 'usage' not in s['enabled']:
                s.setdefault('from', {})['usage'] = str(today)
            s['enabled'] = sorted(set(keys))
        if 'source' in body:
            source = body['source']
            if (
                not isinstance(kind, str)
                or kind not in NAMES
                or not isinstance(source, str)
                or not re.fullmatch('[A-Za-z0-9_.-]{1,48}', source)
            ):
                raise ValueError('数据来源无效')
            s['sources'][kind] = source
            s.setdefault('source_since', {})[kind] = str(day_of(body.get('day', str(today))))
    elif action in ('metrics_delete', 'metrics_restore'):
        if not isinstance(kind, str) or kind not in NAMES:
            raise ValueError('请选择要管理的指标')
        day = body.get('day')
        if day is not None:
            if day_of(day) > today:
                raise ValueError('日期无效')
            if action == 'metrics_delete':
                db.execute('DELETE FROM daily WHERE metric=? AND day=?', (kind, day))
                db.execute('INSERT OR IGNORE INTO excluded VALUES (?,?)', (kind, day))
            else:
                db.execute('DELETE FROM excluded WHERE metric=? AND day=?', (kind, day))
        elif action == 'metrics_delete':
            db.execute('DELETE FROM daily WHERE metric=?', (kind,))
            s.setdefault('from', {})[kind] = str(today + DAY)
            s['enabled'] = [k for k in s['enabled'] if k != kind]
        else:
            s.setdefault('from', {}).pop(kind, None)
        if kind == 'sleep' and action == 'metrics_delete':
            save(db, 'trend', None)
            if day is None:
                save(db, 'care', None)
                s.pop('goals', None)
            else:
                rule = get(db, 'care')
                if rule and rule.get('pending', {}).get('day') == day:
                    rule.pop('pending')
                    rule.pop('episode', None)
                    save(db, 'care', rule)
    save(db, 'prefs', s)


def clear(root, now):
    if (root / DB_NAME).is_file():
        with database(root, write=True) as db:
            for table in ('daily', 'settings', 'excluded'):
                db.execute('DELETE FROM ' + table)
            save(db, 'prefs', {'from': {k: str(datetime.fromtimestamp(now).date() + DAY) for k in NAMES}})
