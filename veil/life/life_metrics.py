"""Role-local daily measurements. The mobile gateway writes, the Hub and phone share queries."""

import calendar
import json
import re
import sqlite3
from bisect import bisect_left, bisect_right
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from statistics import mean

from veil.life.phone_health import (
    instant,
    merge_sleep,
    number,
    select_period,
    snapshot_measurements,
    structured_sleep,
    valid_source,
)

DB_NAME = 'life-metrics.db'
LEGACY_PHONE = 'phone-activity.json'
NAMES = {'sleep': '睡眠', 'steps': '步数', 'heart': '心率', 'usage': '使用情况'}
TOPICS = {**{v: k for k, v in NAMES.items()}, '屏幕使用时间': 'usage', 'App': 'usage', **{k: k for k in NAMES}}
UNITS = {'sleep': 's', 'heart': 'bpm', 'steps': 'count', 'usage': 's'}
DAY = timedelta(days=1)
DAILY_BATCH = 32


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
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.is_file() or not path.stat().st_size:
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
                db.execute("""CREATE INDEX IF NOT EXISTS sleep_duration ON daily(json_extract(body,'$.seconds'), day)
                              WHERE metric='sleep' AND complete=1""")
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


def phone(root):
    # A committed null means disabled, even if interrupted before removal of the old file.
    with database(root) as db:
        data = get(db, 'phone', ...)
        if data is not ...:
            return data
        try:
            legacy = json.loads((root / LEGACY_PHONE).read_text(encoding='utf-8'))
            if not isinstance(legacy, dict):
                raise ValueError('旧手机记录损坏')
            return legacy
        except FileNotFoundError:
            return None


def paired(root):
    try:
        with database(root) as db:
            if db is not None:
                row = db.execute("SELECT value != 'null' FROM settings WHERE name='phone'").fetchone()
                if row:
                    return bool(row[0])
            return (root / LEGACY_PHONE).is_file()
    except OSError:
        return False


def prefs(db):
    return {'enabled': [], 'paused': False, 'care': False, 'apps': False, 'sources': {}, **get(db, 'prefs', {})}


def paused(root):
    with database(root) as db:
        return prefs(db)['paused']


def prune(db, today):
    db.execute(
        'UPDATE daily SET segments=NULL WHERE metric=? AND segments IS NOT NULL AND day<?',
        ('sleep', str(today - 6 * DAY)),
    )


def normalize(row, now):
    fields = {'metric', 'day', 'source', 'observed_at', 'unit', 'complete', 'value', 'deleted'}
    if not isinstance(row, dict) or not row.keys() <= fields:
        raise ValueError('指标字段有误')
    kind, source = row.get('metric'), row.get('source')
    if kind not in ('steps', 'heart', 'sleep') or not valid_source(source) or row.get('unit') != UNITS[kind]:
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
        if (
            not isinstance(value, dict)
            or not value
            or not value.keys() <= {'min', 'max', 'avg', 'latest', 'count', 'measured_at'}
        ):
            raise ValueError('心率请传日统计或最近一次测量')
        body = {
            k: number(v, ceiling=1000 if k != 'count' else 10000000, allow_zero=False)
            for k, v in value.items()
            if k != 'measured_at'
        }
        if 'measured_at' in value:
            measured = instant(value['measured_at'])
            if 'latest' not in value or measured.date() != day or measured > observed:
                raise ValueError('心率测量时间与记录不符')
            body['measured_at'] = measured.isoformat()
        if 'count' in value and type(value['count']) is not int:
            raise ValueError('心率样本数需要整数')
        if not ('latest' in value or {'min', 'max'} <= value.keys()) or ('min' in value) != ('max' in value):
            raise ValueError('心率需要最近值或完整范围')
        if 'min' in value and not value['min'] <= value.get('avg', value['min']) <= value['max']:
            raise ValueError('心率范围错误')
        if 'min' in value and 'latest' in value and not value['min'] <= value['latest'] <= value['max']:
            raise ValueError('最近心率不在本次上报范围内')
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


def _phone_stamp(d):
    return f'{d.year:04}年{d.month:02}月{d.day:02}日 {d.hour:02}:{d.minute:02}'


def _heart_excluded(db, settings, period):
    # A sleep range has no individual timestamps left. Keep it only if all its dates are allowed.
    first, last = day_of(period['start'][:10]), day_of(period['end'][:10])
    return any(excluded(db, settings, 'heart', str(first + i * DAY)) for i in range((last - first).days + 1))


def upsert(db, settings, kind, day, source, observed, complete, body, now):
    def receipt(status, settled=False):
        return dict(metric=kind, day=day, status=status, complete=bool(settled))

    if excluded(db, settings, kind, day):
        return receipt('excluded')
    if kind == 'sleep' and body:
        for period in body.get('choices', [body]):
            wake = period.get('end', day)[:10]
            if 'sleep_hr' in period and ('heart' not in settings['enabled'] or _heart_excluded(db, settings, period)):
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
    merge_sample = False
    if previous:
        if kind == 'heart' and previous['body'] and body:
            old = json.loads(previous['body'])
            # Collection time versions the range only. A point measurement has its own clock.
            prior = instant(old['measured_at']) if old.get('measured_at') else None
            sample = instant(body['measured_at']) if body.get('measured_at') else None
            if prior and sample == prior and old['latest'] != body['latest']:
                raise ValueError('同一测量时间心率不同')
            point = body if sample and (not prior or sample > prior) else old if prior else None
            if 'min' in old and ('min' not in body or version < previous['version'] or previous['complete'] and not complete):
                if point is not body:
                    return receipt('duplicate' if sample and sample == prior else 'older', previous['complete'])
                body, complete = old, previous['complete']
                observed, version = instant(previous['observed']), previous['version']
                merge_sample = True
            elif 'min' not in old:
                if 'min' not in body and prior and point is old:
                    return receipt('duplicate' if sample == prior else 'older')
                merge_sample = bool(prior or sample)
            if point:
                if 'min' in body and not body['min'] <= point['latest'] <= body['max']:
                    raise ValueError('最近心率与范围冲突，请同步全天范围')
                body.update(latest=point['latest'], measured_at=point['measured_at'])
        if version < previous['version'] and not merge_sample:
            return receipt('older', previous['complete'])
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
        if kind != 'usage' and body is not None and previous['complete'] and not complete and 'choices' not in body:
            return receipt('partial', True)
    # A single same-day stage does not identify the main sleep, regardless of clock time.
    if kind == 'sleep' and complete and body and not body.get('confirmed') and not (previous and previous['complete']):
        if body['start'][:10] == day and len(body.get('stages', {})) == 1:
            body = dict(choices=[body], incomplete='仅有单段睡眠，请确认是否为主睡眠')
            complete = False
    content = json.dumps(body, ensure_ascii=False, sort_keys=True) if body is not None else None
    detail = json.dumps(segments) if segments else None
    if previous:
        same = content == previous['body'] and complete == previous['complete'] and detail == previous['segments']
        if same and (source == 'legacy' or kind == 'usage' or version == previous['version']):
            return receipt('duplicate', complete and body)
        # The old Shortcut timestamps single samples to the minute, without a revision number.
        provisional = source == 'legacy' and body and ('choices' in body or body.get('unverified'))
        if version == previous['version'] and kind != 'usage' and not provisional and not merge_sample:
            raise ValueError(f'{day} 同一采集版本内容不同')
    db.execute(
        'INSERT OR REPLACE INTO daily VALUES (?,?,?,?,?,?,?,?,?)',
        (*key, version, observed.isoformat(), now, complete, content, detail),
    )
    return receipt('updated' if previous else 'added', complete and body)


def import_snapshots(db, settings, events, now, *, parsed=None):
    """Consume authorized measurements once. Keep other snapshots in the short-term file."""
    kept, accepted = [], []
    topics = {'睡眠': ('sleep',), '步数': ('steps',), '心率': ('heart',), '心率步数': ('steps', 'heart'), '健康': NAMES}
    for index, (at, kind, value) in enumerate(events):
        label, _, content = value.partition(' ')
        if kind != '快照' or label not in topics:
            kept.append((at, kind, value))
            continue
        try:
            items = list(snapshot_measurements(label, content, at, parsed.get(index) if parsed else None))
        except (ValueError, OverflowError):
            if parsed is not None:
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
                if any(_heart_excluded(db, settings, p) for p in body.get('choices', [body])):
                    content = '；'.join(v for v in content.split('；') if not v.strip().startswith('睡眠心率'))
                if not any(excluded(db, settings, 'sleep', v['end'][:10]) for v in body.get('choices', [])):
                    kept.append((at, kind, label + ' ' + content))
            elif metric == 'heart':
                kept.append((at, kind, f'心率 心率时间：{_phone_stamp(measured)}；心率：{body["latest"]:g}'))
            else:
                pending_steps.append((day, source, measured, body['count']))
        if pending_steps:
            days, source, measured, counts = zip(*pending_steps)
            head = '' if source[0] == 'legacy' else f'日结来源：{source[0]}；采集时间：{_phone_stamp(measured[0])}；'
            stamps = [
                _phone_stamp(d if str(d.date()) == day else datetime.fromisoformat(day))
                for day, d in zip(days, measured)
            ]
            kept.append((at, kind, f'{label} {head}步数日期：{"；".join(stamps)}；步数：{"；".join(map(str, counts))}'))
    events[:] = kept
    return accepted


def recent_snapshots(directory, today):
    with database(directory) as db:
        if db is None:
            return []
        settings = prefs(db)
        return [
            (row['received'], NAMES[kind], row['day'])
            for kind in ('sleep', 'steps', 'heart')
            for row in records(db, kind, today - 6 * DAY, today, settings, received=True)
        ]


def ingest(db, settings, rows, now):
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 128:
        raise ValueError('需要 1–128 项指标')
    result = []
    for i, item in enumerate(rows):
        try:
            kind, day, source, observed, complete, body = normalize(item, now)
            if kind not in settings['enabled']:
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
    refresh = today - 3 * DAY if automatic and request['metric'] == 'daily' else end - 2 * DAY
    restored = set()
    if automatic:
        start = day_of(settings.get('since', {}).get(kind, str(today - 29 * DAY)))
        if request['metric'] == 'daily':
            start = min(start, refresh)
        restored.update(d for d in settings.get('restored', {}).get(kind, []) if d <= str(end))
    else:
        start = day_of(request.get('date_from', str(end - 29 * DAY)))
        if start > end or end > today or (end - start).days > 365:
            raise ValueError('请分年补录')
    dates = {str(start + i * DAY) for i in range((end - start).days + 1)} | restored
    dates.difference_update(r[0] for r in db.execute('SELECT day FROM excluded WHERE metric=?', (kind,)))
    dates.difference_update(
        r[0]
        for r in db.execute(
            'SELECT day FROM daily WHERE metric=? AND source=? AND day>=? AND day<? AND (complete OR body IS NULL)',
            (kind, source, min(dates, default=str(start)), str(refresh)),
        )
    )
    return sorted(d for d in dates if allowed_date(settings, kind, d))


def _daily_job(day, kind, source, now):
    midnight = datetime.combine(day_of(day), datetime.min.time())
    margin = DAY if kind == 'sleep' else timedelta()
    return dict(
        start=(midnight - margin).astimezone().isoformat(),
        end=min(now, (midnight + DAY + margin).astimezone() - timedelta(seconds=1)).isoformat(),
        row=dict(metric=kind, day=day, source=source, unit=UNITS[kind], observed_at=now.isoformat(), complete=True),
    )


def sync_plan(root, request, now):
    """Refresh recent days first. Rotate older gaps so one missing night cannot starve later dates."""
    if not isinstance(request, dict) or not valid_source(request.get('source')):
        raise ValueError('需要同步来源')
    kind, source, today = request.get('metric'), request['source'], now.date()
    automatic = kind == 'daily' and not request.keys() & {'date_from', 'date_to'}
    with database(root, write=automatic) as db:
        settings = prefs(db)
        enabled = set(settings['enabled']) - {'usage'}
        if settings['paused'] or not enabled or kind not in ('daily', *enabled):
            raise ValueError('未开启该指标')
        if kind != 'daily':
            return {'dates': _dates(db, settings, kind, source, today, request)}
        dates = sorted(
            (day, metric)
            for metric in enabled
            for day in _dates(db, settings, metric, source, today, request)
            if metric == 'sleep' or day < str(today)
        )
        if automatic and len(dates) > DAILY_BATCH:
            cut = bisect_left(dates, (str(today - 3 * DAY),))
            older, recent = dates[:cut], dates[cut:]
            cursor = bisect_right(older, tuple(get(db, 'backfill', [])))
            page = (older[cursor:] + older[:cursor])[: DAILY_BATCH - len(recent)]
            save(db, 'backfill', page[-1])
            batch = [*reversed(recent), *page]
        else:
            batch = reversed(dates)
        return {'jobs': [_daily_job(day, metric, source, now) for day, metric in batch]}


def records(db, kind, start, end, settings, *, detail=False, received=False):
    """Resolve one day at a time, newest first, including when a caller only needs the latest day."""
    if db is None:
        return
    changes = sorted(settings['sources'].get(kind, {}).items())
    cursor = db.execute(
        """SELECT day,source,complete,observed,received,body,CASE WHEN ? THEN segments END AS segments
           FROM daily WHERE metric=? AND day BETWEEN ? AND ? AND body IS NOT NULL ORDER BY day DESC,source""",
        (detail, kind, str(start), str(end)),
    )
    for day, candidates in groupby(cursor, itemgetter('day')):
        candidates = list(candidates)
        while changes and changes[-1][0] > day:
            changes.pop()
        chosen = changes[-1][1] if changes else None
        if chosen:
            eligible = [r for r in candidates if r['source'] == chosen]
        else:
            # A provisional reading must not hide a settled day, in either upload order.
            eligible = (
                [r for r in candidates if r['complete']]
                or [r for r in candidates if r['source'] != 'legacy']
                or candidates
            )
            # The automatic import may repeat the same night from the old Shortcut,
            # with different confirmation metadata or optional heart-rate samples.
            if kind == 'sleep' and len(eligible) == 2 and any(r['source'] == 'legacy' for r in eligible):
                bodies = [json.loads(r['body']) for r in eligible]
                for body in bodies:
                    body.pop('confirmed', None)
                    body.pop('sleep_hr', None)
                    if body.get('nap_seconds') == 0:
                        body.pop('nap_seconds')
                if bodies[0] == bodies[1]:
                    eligible = [r for r in eligible if r['source'] != 'legacy']
        result = dict(day=day, complete=False, sources=[r['source'] for r in eligible])
        if len(eligible) == 1:
            row = eligible[0]
            result.update(json.loads(row['body']), complete=bool(row['complete']), observed_at=row['observed'])
            if kind == 'usage':
                if not settings['apps']:
                    result.pop('apps', None)
                # Old rows encoded absent foreground intervals as zero.
                if result['veil_seconds'] == 0:
                    result.update(veil_seconds=None, chat_seconds=None)
            if row['segments']:
                parts = json.loads(row['segments'])
                if result.get('confirmed'):
                    parts = [
                        p
                        for p in parts
                        if p[2] != 'In Bed'
                        and instant(result['start']) <= instant(p[0])
                        and instant(p[1]) <= instant(result['end'])
                    ]
                if not result.get('confirmed') or any(p[1] == result['end'] for p in parts):
                    result['segments'] = parts
        else:
            result['incomplete'] = '来源冲突' if eligible else '所选来源无记录'
        if len(candidates) > 1 or not eligible:
            result['available_sources'] = [r['source'] for r in candidates]
        if received:
            result['received'] = max(r['received'] for r in eligible or candidates)
        yield result


def latest_complete(db, kind, start, end, settings):
    rows = records(db, kind, start, end, settings)
    return next((r for r in rows if r['complete']), None)


def recovered_since(db, settings, anchor, last, goal):
    if anchor >= last:
        return False
    # The index finds possible recoveries. Only the resolved source can settle an agreement.
    candidates = db.execute(
        """SELECT DISTINCT day FROM daily INDEXED BY sleep_duration WHERE metric='sleep' AND complete=1
           AND json_extract(body,'$.seconds')>=? AND day>? AND day<=?""", (goal, str(anchor), str(last))
    )
    for day, in candidates:
        row = latest_complete(db, 'sleep', day, day, settings)
        if row and row['seconds'] >= goal:
            return True
    return False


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
    for row in rows:
        if row['day'] > str(end):
            continue
        if row['day'] != str(end) or not row['complete'] or row['seconds'] >= (goal_for(settings, row['day']) or 0):
            break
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
    valid = [v for v in rows if v['complete']]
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
        sources=sorted({s for r in rows for s in r['sources']}),
        latest=max((r['observed_at'] for r in rows if 'observed_at' in r), key=instant, default=None),
    )
    if kind == 'heart':
        sample = max((r for r in rows if 'latest' in r), key=lambda r: r['day'], default=None)
        if sample:
            result['last_sample'] = dict(
                bpm=sample['latest'],
                day=sample['day'],
                measured_at=sample.get('measured_at'),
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
        covered = [r for r in valid if r['veil_seconds'] is not None]
        result.update(
            pwa_days=len(covered),
            veil_seconds=sum(r['veil_seconds'] for r in covered) if covered else None,
            chat_seconds=sum(r['chat_seconds'] for r in covered) if covered else None,
            recorded_seconds=sum(r['recorded_seconds'] for r in valid),
            basis='仅已记录的完整区间，非系统屏幕时间',
        )
        if app:
            covered = [r['apps'] for r in valid if 'apps' in r]
            if not covered:
                result['app'] = dict(name=app, covered_days=0, unavailable='该时段没有可用的 App 明细')
                return result
            found = [a for apps in covered for a in apps if a['name'] == app]
            result['app'] = dict(
                name=app,
                covered_days=len(covered),
                days=len(found),
                opens=sum(a['opens'] for a in found),
                seconds=sum(a['seconds'] or 0 for a in found) if any(a['seconds'] is not None for a in found) else None,
            )
    return result


def report(db, settings, args, today, *, mobile):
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
    rolling = not args.keys() & {'date_from', 'date_to'} and args.get('period') in (None, '7d', '30d')
    anchor = sleep_end(db, today) if kind == 'sleep' and rolling else today
    start, end, before, until = period_bounds(args, anchor)
    detail = kind == 'sleep' and start == end and start >= today - 6 * DAY
    rows = list(records(db, kind, start, end, settings, detail=detail))
    current = aggregate(rows, kind, start, end, settings, app)
    prev = list(records(db, kind, before, until, settings))
    prior = aggregate(prev, kind, before, until, settings, app)
    out = dict(metric=kind, current=current, previous=prior)
    out['sync'] = dict(enabled=kind in settings['enabled'], paused=settings['paused'])
    if kind == 'usage' or args.get('compare') in ('usage', '使用情况'):
        tracking = out['sync']
        if kind != 'usage':
            tracking = out['usage_tracking'] = dict(enabled='usage' in settings['enabled'], paused=settings['paused'])
        tracking.update(
            since=settings.get('since', {}).get('usage'),
            basis='只统计已结算日，今天未结算。今昨的短期明细另查 view=stats，不自动补存开启前的记录。',
        )
    issues = {r['day']: r['incomplete'] for r in rows if r.get('incomplete') and r['day'] in current['missing']}
    if issues:
        out['sync']['issues'] = issues
    if db is not None:
        latest = latest_complete(db, kind, '', today, settings)
        out['sync'].update(
            attempted_at=get(db, 'attempt:' + kind),
            accepted_at=get(db, 'sync:' + kind),
            last_complete=latest and latest['day'],
            error=get(db, 'error:' + kind),
        )
    compare = args.get('compare')
    if compare is not None:
        if kind != 'sleep' or compare not in ('usage', 'steps', '使用情况', '步数'):
            raise ValueError('睡眠可对照步数或使用情况')
        other = TOPICS[compare]
        # Compare sleep ending on day D with activity before sleep, not after waking.
        values = {r['day']: r for r in records(db, other, start - DAY, end - DAY, settings)}
        pairs = []
        field = 'count' if other == 'steps' else 'recorded_seconds'
        for row in rows:
            day = row['day']
            prior_day = str(day_of(day) - DAY)
            value = values.get(prior_day)
            if row['complete'] and value and value['complete']:
                pairs.append([day, row['seconds'], prior_day, value[field], as_clock(bedtime(row))])
        out['overlap'] = dict(
            metric=other,
            unit=UNITS[other],
            count=len(pairs),
            basis='醒来日、睡眠秒、前一日、前一日值、入睡时间。仅含双方都有完整记录的日期。',
            pairs=pairs[offset : offset + limit],
        )
    if mobile or 'limit' in args or 'offset' in args or start == end:
        out['rows'] = rows[offset : offset + limit]
        if offset + limit < len(rows):
            out['next_offset'] = offset + limit
    return out


def confirm_sleep(db, body, today):
    """The phone selects from the exact candidates it saw, never a supplied duration."""
    day = str(day_of(body.get('day')))
    settings = prefs(db)
    row = next(records(db, 'sleep', day, day, settings), None)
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
    if _heart_excluded(db, settings, selected):
        selected.pop('sleep_hr', None)
    if wake != day:
        selected['batch_day'] = day
    db.execute(
        "UPDATE daily SET day=?,complete=1,body=? WHERE metric='sleep' AND day=? AND source=?",
        (wake, json.dumps(selected, ensure_ascii=False, sort_keys=True), day, source),
    )
    return {'ok': True, 'day': wake}


def configure(db, s, body, now):
    today = datetime.fromtimestamp(now).date()
    action = body['action']
    kind = body.get('metric')
    if action == 'metrics_settings':
        had_details = s['apps'] and 'usage' in s['enabled']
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
        if had_details != (s['apps'] and 'usage' in s['enabled']):
            windows = s.setdefault('app_windows', [[0, None]] if had_details else [])
            cutoff = datetime.combine(today - DAY, datetime.min.time()).timestamp()
            windows[:] = [w for w in windows if w[1] is None or w[1] > cutoff]
            if had_details:
                windows[-1][1] = now
            else:
                windows.append([now, None])
        if 'source' in body:
            source = body['source']
            if not isinstance(kind, str) or kind not in NAMES or not valid_source(source, allow_legacy=True):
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
                if day not in exceptions and day < max(s.get(k, {}).get(kind, '') for k in ('since', 'from')):
                    exceptions.append(day)
        elif action == 'metrics_delete':
            db.execute('DELETE FROM daily WHERE metric=?', (kind,))
            s.setdefault('from', {})[kind] = str(today + DAY)
            s.get('restored', {}).pop(kind, None)
            s['enabled'] = [k for k in s['enabled'] if k != kind]
            if kind == 'usage':
                s.pop('app_windows', None)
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
                   AND (? IS NULL OR day >= ?)""",
                (day, day),
            ):
                sleep = json.loads(row['body'])
                changed = False
                for option in sleep.get('choices', [sleep]):
                    if 'sleep_hr' in option and (not day or option['start'][:10] <= day <= option['end'][:10]):
                        del option['sleep_hr']
                        changed = True
                if not changed:
                    continue
                db.execute(
                    'UPDATE daily SET body=? WHERE rowid=?',
                    (json.dumps(sleep, ensure_ascii=False, sort_keys=True), row['rowid']),
                )


def clear(db, now):
    for table in ('daily', 'settings', 'excluded'):
        db.execute('DELETE FROM ' + table)
    tomorrow = str(datetime.fromtimestamp(now).date() + DAY)
    save(db, 'prefs', {'cleared_at': now, 'from': {k: tomorrow for k in NAMES if k != 'usage'}})
