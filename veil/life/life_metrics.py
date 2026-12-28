"""Role-local daily measurements. The mobile gateway writes, the Hub and phone share queries."""

import calendar
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean

from veil.life.phone_health import (
    DATE,
    instant,
    merge_sleep,
    number,
    select_period,
    snapshot_measurements,
    structured_sleep,
)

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
    if not write and (not path.is_file() or not path.stat().st_size):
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
                db.execute('CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)')
                db.execute("""CREATE TABLE IF NOT EXISTS daily (
                    metric TEXT, day TEXT, source TEXT, version REAL, observed TEXT, received REAL,
                    complete INTEGER, body TEXT, segments TEXT, PRIMARY KEY(metric,day,source))""")
                db.execute('CREATE TABLE IF NOT EXISTS excluded (metric TEXT, day TEXT, PRIMARY KEY(metric,day))')
                db.execute('BEGIN IMMEDIATE')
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
        if not complete and body.pop('choices', None):
            body['incomplete'] = '睡眠尚未结算'
        complete = complete and 'incomplete' not in body and bool(body)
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


def allowed_date(settings, kind, day):
    return day >= settings.get('from', {}).get(kind, '') or day in settings.get('restored', {}).get(kind, [])


def excluded(db, settings, kind, day):
    return not allowed_date(settings, kind, day) or (
        db is not None
        and db.execute('SELECT 1 FROM excluded WHERE metric=? AND day=?', (kind, day)).fetchone() is not None
    )


def upsert(db, settings, kind, day, source, observed, complete, body, now):
    def receipt(status, settled=False):
        return dict(metric=kind, day=day, status=status, complete=bool(settled))

    if excluded(db, settings, kind, day):
        return receipt('excluded')
    if kind == 'sleep' and body:
        for period in body.get('choices', [body]):
            wake = period.get('end', day)[:10]
            if 'heart' not in settings['enabled'] or excluded(db, settings, 'heart', wake):
                period.pop('sleep_hr', None)
            if wake == day:
                continue
            if excluded(db, settings, 'sleep', wake):
                return receipt('excluded')
            prior = db.execute(
                "SELECT body FROM daily WHERE metric='sleep' AND day=? AND source=?", (wake, source)
            ).fetchone()
            if prior and prior[0]:
                selected = json.loads(prior[0])
                if selected.get('batch_day') == day and all(
                    selected[k] == period[k] for k in ('start', 'end', 'seconds')
                ):
                    day = wake
                    return receipt('duplicate', True)
    key = kind, day, source
    previous = db.execute('SELECT * FROM daily WHERE metric=? AND day=? AND source=?', key).fetchone()
    version = observed.timestamp()
    segments = body.pop('segments', None) if body else None
    if day < str(datetime.fromtimestamp(now).date() - 6 * DAY):
        segments = None
    if previous:
        if version < previous['version']:
            return receipt('older', previous['complete'])
        if kind == 'heart' and previous['body'] and body and 'min' in body and 'latest' not in body:
            sample = json.loads(previous['body'])
            if sample.get('measured_at') and body['min'] <= sample['latest'] <= body['max']:
                body.update(latest=sample['latest'], measured_at=sample['measured_at'])
        if kind == 'sleep' and previous['body'] and body and (complete or 'choices' in body):
            merged = merge_sleep(
                json.loads(previous['body']),
                json.loads(previous['segments'] or 'null'),
                body,
                segments,
                legacy=source == 'legacy',
            )
            if merged is None:
                return receipt('older', True)
            body, segments = merged
            complete = 'end' in body
        if body is not None and previous['complete'] and not complete and 'choices' not in body:
            return receipt('partial', True)
    content = json.dumps(body, ensure_ascii=False, sort_keys=True) if body is not None else None
    detail = json.dumps(segments) if segments else None
    if previous:
        same = content == previous['body'] and complete == previous['complete'] and detail == previous['segments']
        if same and (source == 'legacy' or kind == 'usage' or version == previous['version']):
            return receipt('duplicate', complete and body)
        # The old Shortcut timestamps single samples to the minute, without a revision number.
        provisional = source == 'legacy' and body and ('choices' in body or body.get('unverified'))
        if version == previous['version'] and kind != 'usage' and not provisional:
            raise ValueError(f'{day} 同一采集版本内容不同')
    db.execute(
        'INSERT OR REPLACE INTO daily VALUES (?,?,?,?,?,?,?,?,?)',
        (*key, version, observed.isoformat(), now, complete, content, detail),
    )
    return receipt('updated' if previous else 'added', complete and body)


def import_snapshots(db, events, now, *, incoming=False):
    """Consume authorized measurements once. Keep other snapshots in the short-term file."""
    settings = prefs(db)
    kept, accepted = [], []
    topics = {'睡眠': ('sleep',), '步数': ('steps',), '心率': ('heart',), '心率步数': ('steps', 'heart'), '健康': NAMES}
    for at, kind, value in events:
        label, _, content = value.partition(' ')
        if kind != '快照' or label not in topics:
            kept.append((at, kind, value))
            continue
        try:
            items = list(snapshot_measurements(label, content, at))
        except (ValueError, OverflowError):
            if incoming:
                raise
            # An old free-text snapshot must not prevent pairing, opt-in or deletion.
            items = []
        if not items:
            day = str(datetime.fromtimestamp(at).date())
            if not any(excluded(db, settings, k, day) for k in topics[label]):
                kept.append((at, kind, value))
            continue
        pending_steps = []
        for metric, day, source, measured, complete, body in items:
            if metric in settings['enabled']:
                accepted.append(upsert(db, settings, metric, day, source, measured, complete, body, now))
            elif excluded(db, settings, metric, day):
                accepted.append(dict(metric=metric, day=day, status='excluded', complete=False))
            elif metric == 'sleep':
                if excluded(db, settings, 'heart', day):
                    content = '；'.join(v for v in content.split('；') if not v.strip().startswith('睡眠心率'))
                if not any(excluded(db, settings, 'sleep', v['end'][:10]) for v in body.get('choices', [])):
                    kept.append((at, kind, label + ' ' + content))
            elif metric == 'heart':
                kept.append((at, kind, f'心率 心率时间：{measured.strftime(DATE)}；心率：{body["latest"]:g}'))
            else:
                pending_steps.append((day, source, measured, body['count']))
        if pending_steps:
            days, source, measured, counts = zip(*pending_steps)
            head = '' if source[0] == 'legacy' else f'日结来源：{source[0]}；采集时间：{measured[0].strftime(DATE)}；'
            stamps = [
                d.strftime(DATE) if str(d.date()) == day else f'{day_of(day):%Y年%m月%d日} 00:00'
                for day, d in zip(days, measured)
            ]
            kept.append((at, kind, f'{label} {head}步数日期：{"；".join(stamps)}；步数：{"；".join(map(str, counts))}'))
    events[:] = kept
    return accepted


def recent_snapshots(directory, today):
    with database(directory) as db:
        if db is None:
            return []
        rows = db.execute(
            """SELECT day,metric,MAX(observed) FROM daily WHERE metric IN ('heart','steps','sleep') AND body IS NOT NULL
                           AND day BETWEEN ? AND ? GROUP BY day,metric ORDER BY day""",
            (str(today - 6 * DAY), str(today)),
        )
        return [
            (datetime.combine(day_of(day), instant(at).astimezone().time()).timestamp(), '快照', NAMES[metric])
            for day, metric, at in rows
        ]


def ingest(db, rows, now):
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 128:
        raise ValueError('需要 1–128 项指标')
    settings = prefs(db)
    result = []
    for i, item in enumerate(rows):
        try:
            kind, day, source, observed, complete, body = normalize(item, now)
            if settings['paused'] or kind not in settings['enabled']:
                raise ValueError('请在足迹中开启该指标的长期保存')
            if kind == 'sleep' and isinstance(item.get('value'), str) and not body:
                result.append(dict(metric=kind, day=day, status='missing', complete=False))
            else:
                result.append(upsert(db, settings, kind, day, source, observed, complete, body, now))
        except (ValueError, OverflowError) as exc:
            raise ValueError(f'第 {i + 1} 项 {exc}') from exc
    return result


def _dates(db, settings, kind, source, today, request):
    automatic = not request.keys() & {'date_from', 'date_to'}
    end = today - DAY if automatic and kind != 'sleep' else day_of(request.get('date_to', str(today)))
    refresh = today - 3 * DAY if automatic and request.get('metric') == 'daily' else end - 2 * DAY
    if automatic:
        first = settings.get('since', {}).get(kind, str(today - 29 * DAY))
        if request.get('metric') == 'daily':
            first = min(first, str(refresh))
        start = day_of(min([first, *settings.get('restored', {}).get(kind, [])]))
    else:
        start = day_of(request.get('date_from', str(end - 29 * DAY)))
        if start > end or end > today or (end - start).days > 365:
            raise ValueError('请分年补录')
    skip = {r[0] for r in db.execute('SELECT day FROM excluded WHERE metric=?', (kind,))}
    # Always refresh the last three days for late data. Older gaps stay eligible until settled.
    skip.update(
        r[0]
        for r in db.execute(
            'SELECT day FROM daily WHERE metric=? AND source=? AND day>=? AND day<? AND (complete OR body IS NULL)',
            (kind, source, str(start), str(refresh)),
        )
    )
    dates = (str(start + i * DAY) for i in range((end - start).days + 1))
    return [d for d in dates if d not in skip and allowed_date(settings, kind, d)]


def sync_plan(root, request, now):
    """One Shortcut can fill these per-day templates without reading any previous values."""
    if not isinstance(request, dict) or not isinstance(request.get('source'), str):
        raise ValueError('需要同步来源')
    kind, source = request.get('metric'), request['source']
    if not re.fullmatch('[A-Za-z0-9_.-]{1,48}', source) or source == 'legacy':
        raise ValueError('请提供已核对的来源')
    with database(root) as db:
        settings = prefs(db)
        enabled = set(settings['enabled']) - {'usage'}
        if settings['paused'] or not enabled or kind not in ('daily', *enabled):
            raise ValueError('未开启该指标')
        if kind != 'daily':
            return {'dates': _dates(db, settings, kind, source, now.date(), request)}
        jobs = []
        for metric in sorted(enabled):
            for day in _dates(db, settings, metric, source, now.date(), request):
                if metric != 'sleep' and day >= str(now.date()):
                    continue
                midnight = datetime.combine(day_of(day), datetime.min.time())
                margin = DAY if metric == 'sleep' else timedelta()
                row = dict(
                    metric=metric,
                    day=day,
                    source=source,
                    unit=UNITS[metric],
                    observed_at=now.isoformat(),
                    complete=True,
                )
                jobs.append(
                    dict(
                        start=(midnight - margin).astimezone().isoformat(),
                        end=min(now, (midnight + DAY + margin).astimezone() - timedelta(seconds=1)).isoformat(),
                        row=row,
                    )
                )
        return {'jobs': sorted(jobs, key=lambda j: j['row']['day'], reverse=True)}


def records(db, kind, start, end, settings):
    if db is None:
        return {}
    changes = sorted(settings['sources'].get(kind, {}).items(), reverse=True)
    days = {}
    for row in db.execute(
        """SELECT day,source,complete,observed,body FROM daily WHERE metric=? AND day BETWEEN ? AND ?
           AND body IS NOT NULL ORDER BY day,source""",
        (kind, str(start), str(end)),
    ):
        days.setdefault(row['day'], []).append(row)
    rows = {}
    for day, candidates in days.items():
        chosen = next((value for since, value in changes if since <= day), None)
        if chosen:
            eligible = [r for r in candidates if r['source'] == chosen]
        else:
            # A provisional reading must not hide a settled day, in either upload order.
            eligible = (
                [r for r in candidates if r['complete']]
                or [r for r in candidates if r['source'] != 'legacy']
                or candidates
            )
            # The first automatic import may repeat the exact same night from the old Shortcut.
            if kind == 'sleep' and len(eligible) == 2 and eligible[0]['body'] == eligible[1]['body']:
                eligible = [r for r in eligible if r['source'] != 'legacy']
        sources = [r['source'] for r in eligible]
        if len(eligible) == 1:
            row = eligible[0]
            rows[day] = dict(
                day=day,
                complete=bool(row['complete']),
                sources=sources,
                observed_at=row['observed'],
                **json.loads(row['body']),
            )
        else:
            reason = '来源冲突' if eligible else '所选来源无记录'
            rows[day] = dict(day=day, complete=False, incomplete=reason, sources=sources)
        if len(candidates) > 1 or not eligible:
            rows[day]['available_sources'] = [r['source'] for r in candidates]
    return rows


def sleep_end(db, today):
    # Until the morning report arrives the last recorded night is yesterday.
    if db is not None:
        row = db.execute(
            "SELECT MAX(day) FROM daily WHERE metric='sleep' AND body IS NOT NULL AND day>=? AND day<=?",
            (str(today - DAY), str(today)),
        ).fetchone()
        if row[0]:
            return day_of(row[0])
    return today


def streak(rows, end, settings):
    count = 0
    while (row := rows.get(str(end))) and row['complete'] and row['seconds'] < (goal_for(settings, str(end)) or 0):
        count += 1
        end -= DAY
    return count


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
    if kind == 'heart':
        sample = max(
            (r for r in rows.values() if 'latest' in r),
            key=lambda r: instant(r.get('measured_at', r['observed_at'])),
            default=None,
        )
        if sample:
            result['last_sample'] = dict(
                bpm=sample['latest'],
                measured_at=sample.get('measured_at', sample['observed_at']),
                sources=sample['sources'],
            )
    if not valid:
        return result
    if kind == 'sleep':
        nights = [r for r in valid if 'awakenings' in r]
        result['awakening_nights'] = len(nights)
        if nights:
            result.update(
                awakenings=sum(r['awakenings'] for r in nights),
                mean_awakenings=round(mean(r['awakenings'] for r in nights), 2),
                mean_awake_seconds=round(mean(r['night_awake'] for r in nights)),
                longest_awake_seconds=max(r['longest_awake'] for r in nights),
            )
        times = [bedtime(r) for r in valid]
        goals = [(r, goal_for(settings, r['day'])) for r in valid]
        result.update(
            mean_seconds=round(mean(r['seconds'] for r in valid)),
            total_seconds=sum(r['seconds'] for r in valid),
            mean_bedtime=as_clock(mean(times)) if max(times) - min(times) < 720 else None,
            goal_seconds=goal_for(settings, str(end)),
            goal_nights=sum(bool(g) for _, g in goals),
            below=sum(r['seconds'] < g for r, g in goals if g),
            streak=streak(rows, end, settings),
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
    limit, offset = args.get('limit', 7), args.get('offset', 0)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError('分页无效')
    with database(root) as db:
        settings = prefs(db)
        rolling = not args.keys() & {'date_from', 'date_to'} and args.get('period') in (None, '7d', '30d')
        anchor = sleep_end(db, today) if kind == 'sleep' and rolling else today
        start, end, before, until = period_bounds(args, anchor)
        rows = records(db, kind, start, end, settings)
        if not settings['apps'] and kind == 'usage':
            for row in rows.values():
                row.pop('apps', None)
        current = aggregate(rows, kind, start, end, settings, app)
        prev = records(db, kind, before, until, settings)
        prior = aggregate(prev, kind, before, until, settings, app if settings['apps'] else None)
        out = dict(metric=kind, current=current, previous=prior)
        if mobile:
            dates = (
                db.execute(
                    """SELECT DISTINCT day FROM daily WHERE metric=? AND complete
                                  AND body IS NOT NULL ORDER BY day DESC""",
                    (kind,),
                )
                if db
                else ()
            )
            latest = next((d for (d,) in dates if records(db, kind, d, d, settings)[d]['complete']), None)
            out['sync'] = dict(
                attempted_at=get(db, 'attempt:' + kind),
                accepted_at=get(db, 'sync:' + kind),
                last_complete=latest,
                error=get(db, 'error:' + kind),
            )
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
                        [
                            day,
                            row['seconds'],
                            prior_day,
                            value['count' if other == 'steps' else 'recorded_seconds'],
                            bedtime(row),
                        ]
                    )
            pairs.reverse()
            cut = mean(v[4] for v in pairs) if pairs else 0
            groups = [[v[3] for v in pairs if (v[4] > cut) == flag] for flag in (True, False)]
            for item in pairs:
                item[4] = as_clock(item[4])
            out['overlap'] = dict(
                metric=other,
                unit=UNITS[other],
                count=len(pairs),
                basis='醒来日、睡眠秒、前一日、前一日值、入睡时间。按重合夜的平均入睡时间分组，不能证明因果',
                bedtime_cutoff=as_clock(cut) if pairs else None,
                later_days=len(groups[0]),
                other_days=len(groups[1]),
                pairs=pairs[offset : offset + limit],
                later_mean=mean(groups[0]) if groups[0] else None,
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
                    segments = json.loads(detail[0])
                    if row.get('confirmed'):
                        segments = [
                            part
                            for part in segments
                            if instant(row['start']) <= instant(part[0])
                            and instant(part[1]) <= instant(row['end'])
                            and part[2] != 'In Bed'
                        ]
                    if segments and (not row.get('confirmed') or any(seg[1] == row['end'] for seg in segments)):
                        row['segments'] = segments
        if mobile or 'limit' in args or 'offset' in args or start == end:
            series = list(reversed(rows.values()))
            out['rows'] = series[offset : offset + limit]
            if offset + limit < len(series):
                out['next_offset'] = offset + limit
        return out


def confirm_sleep(root, body, today):
    """The phone selects from the exact candidates it saw, never a supplied duration."""
    day = str(day_of(body.get('day')))
    with database(root, write=True) as db:
        settings = prefs(db)
        row = records(db, 'sleep', day, day, settings).get(day)
        if not row or len(row['sources']) != 1 or row['observed_at'] != body.get('observed_at') or row['complete']:
            raise ValueError('记录已变化，请刷新后确认')
        source = row['sources'][0]
        if body.get('source', source) != source or ('source' not in body and 'available_sources' in row):
            raise ValueError('睡眠来源已变化，请刷新后确认')
        selected = select_period(row, body.get('start'), body.get('end'))
        if not selected:
            raise ValueError('请选择已上报的睡眠时段')
        wake = selected['end'][:10]
        if (
            wake > str(today)
            or excluded(db, settings, 'sleep', wake)
            or wake != day
            and db.execute("SELECT 1 FROM daily WHERE metric='sleep' AND day=?", (wake,)).fetchone()
        ):
            raise ValueError('醒来日已有记录或已排除，请先核对')
        if excluded(db, settings, 'heart', wake):
            selected.pop('sleep_hr', None)
        if wake != day:
            selected['batch_day'] = day
        db.execute(
            "UPDATE daily SET day=?,complete=1,body=? WHERE metric='sleep' AND day=? AND source=?",
            (wake, json.dumps(selected, ensure_ascii=False, sort_keys=True), day, source),
        )
        return {'ok': True, 'day': wake}


def record_usage(root, day, stats, now, final):
    with database(root, write=True) as db:
        settings = prefs(db)
        if 'usage' not in settings['enabled'] or not allowed_date(settings, 'usage', day):
            return
        body = dict(
            veil_seconds=stats['veil_seconds'],
            chat_seconds=stats['chat_seconds'],
            veil_opens=stats['veil_opens'],
            recorded_seconds=stats['recorded_seconds'],
        )
        if settings['apps']:
            body['apps'] = stats['apps']
        receipt = upsert(
            db,
            settings,
            'usage',
            day,
            'footprints',
            datetime.fromtimestamp(now).astimezone(),
            final and bool(body['recorded_seconds']),
            body,
            now,
        )
        if receipt['status'] in ('added', 'updated'):
            save(db, 'sync:usage', now)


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
                limits = s.setdefault('from', {})
                limits['usage'] = max(limits.get('usage', ''), str(today))
            for metric in set(keys) - set(s['enabled']):
                s.setdefault('since', {}).setdefault(metric, str(today))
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
            since = day_of(body.get('day', str(today)))
            if (
                since > today
                or not db.execute(
                    'SELECT 1 FROM daily WHERE metric=? AND source=? AND body IS NOT NULL LIMIT 1', (kind, source)
                ).fetchone()
            ):
                raise ValueError('请选择已有来源和生效日期')
            s['sources'].setdefault(kind, {})[str(since)] = source
    elif action in ('metrics_delete', 'metrics_restore'):
        if not isinstance(kind, str) or kind not in NAMES:
            raise ValueError('请选择要管理的指标')
        day = body.get('day')
        if 'day' in body:
            if day_of(day) > today:
                raise ValueError('日期无效')
            exceptions = s.setdefault('restored', {}).setdefault(kind, [])
            if action == 'metrics_delete':
                if day in exceptions:
                    exceptions.remove(day)
                db.execute('DELETE FROM daily WHERE metric=? AND day=?', (kind, day))
                db.execute('INSERT OR IGNORE INTO excluded VALUES (?,?)', (kind, day))
            else:
                db.execute('DELETE FROM excluded WHERE metric=? AND day=?', (kind, day))
                if not allowed_date(s, kind, day):
                    exceptions.append(day)
        elif action == 'metrics_delete':
            db.execute('DELETE FROM daily WHERE metric=?', (kind,))
            s.setdefault('from', {})[kind] = str(today + DAY)
            s.get('restored', {}).pop(kind, None)
            s['enabled'] = [k for k in s['enabled'] if k != kind]
            s['sources'].pop(kind, None)
            s.get('since', {}).pop(kind, None)
        else:
            s.setdefault('from', {}).pop(kind, None)
        if action == 'metrics_delete':
            save(db, 'error:' + kind, None)
            if day is None:
                save(db, 'sync:' + kind, None)
                save(db, 'attempt:' + kind, None)
        if action == 'metrics_delete' and day and kind == 'sleep':
            db.execute(
                """DELETE FROM daily WHERE metric='sleep' AND EXISTS (
                          SELECT 1 FROM json_each(body, '$.choices')
                          WHERE substr(json_extract(value,'$.end'),1,10)=?)""",
                (day,),
            )
        if kind == 'heart' and action == 'metrics_delete':
            for row in db.execute(
                """SELECT rowid,body FROM daily WHERE metric='sleep' AND body LIKE '%"sleep_hr"%'
                   AND (? IS NULL OR day=? OR body LIKE ?)""",
                (day, day, f'%{day}T%'),
            ):
                sleep = json.loads(row['body'])
                for option in sleep.get('choices', [sleep]):
                    if not day or option.get('end', '')[:10] == day:
                        option.pop('sleep_hr', None)
                db.execute(
                    'UPDATE daily SET body=? WHERE rowid=?',
                    (json.dumps(sleep, ensure_ascii=False, sort_keys=True), row['rowid']),
                )
    save(db, 'prefs', s)


def clear(root, now):
    if (root / DB_NAME).is_file():
        with database(root, write=True) as db:
            for table in ('daily', 'settings', 'excluded'):
                db.execute('DELETE FROM ' + table)
            save(db, 'prefs', {'from': {k: str(datetime.fromtimestamp(now).date() + DAY) for k in NAMES}})
