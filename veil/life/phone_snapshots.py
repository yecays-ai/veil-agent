"""One view of short-lived Shortcut snapshots and stored daily facts for phone and chat."""

import json
from datetime import datetime, timedelta

from veil.life import life_metrics as metrics
from veil.life.phone_health import text_sleep

_WEATHER_SNAPSHOTS = ('位置天气', '位置与天气')
_WEATHER_QUERIES = (*_WEATHER_SNAPSHOTS, '位置', '天气')


def duration(seconds):
    if seconds < 120:
        return f'{int(seconds)} 秒'
    hours, minutes = divmod(int(seconds) // 60, 60)
    return (f'{hours} 小时' if hours else '') + (f'{minutes} 分' if minutes else '')


def timeline_events(directory, events, today):
    daily = [(at, '日记录', (name, day)) for at, name, day in metrics.recent_snapshots(directory, today)]
    return sorted(events + daily, key=lambda row: row[0])


def _sleep_detail(row):
    parts = ['已记录睡眠 ' + duration(row['seconds'])]
    if 'awakenings' in row:
        parts.append(f'夜间清醒 {row["awakenings"]} 次，共 {duration(row["night_awake"])}')
    else:
        parts.append('清醒次数未知')
    if hr := row.get('sleep_hr'):
        parts.append(f'睡眠心率 {hr["min"]:g}–{hr["max"]:g} 次/分')
    return '；'.join(parts)


def _snapshot_summary(topic, content, items):
    if topic in ('步数', '心率', '心率步数', *_WEATHER_SNAPSHOTS) and len(content) <= 120:
        return content
    if topic not in ('健康', '睡眠'):
        return '已更新'
    fields = [
        part.strip()
        for part in content.split('；')
        if part.strip().startswith(('今日步数', '最近心率', '睡眠心率')) and len(part.strip()) <= 80
    ]
    info = items[0][-1] if items and topic == '睡眠' else text_sleep(content)
    if 'seconds' in info:
        fields.insert(0, _sleep_detail(info))
    elif 'incomplete' in info:
        fields.insert(0, info['incomplete'])
    return '；'.join(fields) or '已更新，详见单日'


def _daily_detail(name, row):
    if 'incomplete' in row:
        return row['incomplete']
    if 'seconds' in row:
        return _sleep_detail(row)
    if 'min' in row:
        return f'心率 {row["min"]:g}–{row["max"]:g} 次/分'
    if 'latest' in row:
        return f'最近心率 {row["latest"]:g} 次/分 · {row.get("measured_at", "测量时间未知")}'
    if 'recorded_seconds' in row:
        return '已记录 ' + duration(row['recorded_seconds'])
    return f'{name} {row.get("count", "—")}' + ('（待核对）' if row.get('unverified') else '')


def history(directory, events, topic, day, now, offset, limit, *, mobile=False):
    today = datetime.fromtimestamp(now).date()
    if day in ('today', 'yesterday'):
        day = str(today - timedelta(days=day == 'yesterday'))
    index = day in ('', 'recent')
    custom = False
    lines = []
    alternatives = []
    for stamp, kind, value in reversed(events):
        if kind not in ('记录', '快照', '位置'):
            continue
        moment = datetime.fromtimestamp(stamp)
        if not index and str(moment.date()) != day:
            continue
        if kind == '位置':
            if topic == '位置':
                lines.append(f'{moment:%Y-%m-%d %H:%M:%S} 位置 {value}')
            continue
        label, items, content = value if kind == '快照' else value.partition(' ')
        if kind == '记录' and label == topic:
            custom = True
            lines.append(f'{moment:%Y-%m-%d %H:%M:%S} 记录 {label}（{content}）')
        elif kind == '快照':
            if label != topic and not (topic in _WEATHER_QUERIES and label in _WEATHER_SNAPSHOTS):
                continue
            if not content:
                content = '；'.join(f'{d} {_daily_detail(metrics.NAMES[k], body)}' for k, d, *_, body in items)
            detail = _snapshot_summary(label, content, items) if index else content
            target = lines if label == topic or topic in _WEATHER_SNAPSHOTS else alternatives
            target.append(f'{moment:%Y-%m-%d %H:%M:%S} 快照 {detail}')
    # Exact custom names like “天气” still take precedence over the combined snapshot.
    lines = sorted(lines + alternatives, reverse=True) if topic == '位置' and not custom else lines or alternatives
    more = offset + limit < len(lines)
    lines = lines[offset : offset + limit]
    topics = ('心率', '步数') if topic == '心率步数' else (topic,)
    if topics[0] in metrics.TOPICS:
        with metrics.database(directory) as db:
            settings = metrics.prefs(db)
            for name in topics:
                metric = metrics.TOPICS[name]
                end = metrics.sleep_end(db, today) if index and metric == 'sleep' else today
                start, end = (end - 6 * metrics.DAY, end) if index else (day, day)
                detail = not index and not mobile and metric == 'sleep' and day >= str(today - 6 * metrics.DAY)
                rows = list(metrics.records(db, metric, start, end, settings, detail=detail))
                more |= offset + limit < len(rows)
                for row in rows[offset : offset + limit]:
                    if index:
                        row.pop('apps', None)
                    if mobile:
                        lines.append(_daily_detail(name, row) + ('' if row['complete'] else '（未结算）'))
                    else:
                        lines.append(f'{name} 日记录 ' + json.dumps(row, ensure_ascii=False))
    header = f'{topic} · 最近7个自然日，按日期展开详情（day=YYYY-MM-DD）' if index else f'{topic} · {day} 的上报记录'
    if index and (custom or (not lines and topic not in metrics.TOPICS and topic not in _WEATHER_QUERIES)):
        header = f'{topic} · 自定义记录仅含今天和昨天，快照最多7天（day=YYYY-MM-DD）'
    if more:
        header += f' · 下一页 offset={offset + limit}'
    if not lines and not offset and topic in _WEATHER_QUERIES:
        return header, '这段时间没有收到位置天气快照，需要手机单独上报。'
    return header, '\n'.join(lines) or '没有符合条件的上报记录。'


def phone_query_summary(args):
    if not isinstance(args, dict):
        return 'check_phone'
    if args.get('view') == 'live':
        return '实时心率'
    topic = args.get('topic')
    if isinstance(topic, str):
        topic = topic.strip()
        if topic in _WEATHER_QUERIES:
            return '位置与天气'
        if topic in metrics.TOPICS:
            return metrics.NAMES[metrics.TOPICS[topic]]
        if topic == '心率步数':
            return '心率与步数'
    return '使用统计' if args.get('view') == 'stats' else 'check_phone'
