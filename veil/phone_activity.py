"""Role-local iPhone reports. Only the paired gateway can issue reporting keys."""
import base64
import hmac
import json
import re
import secrets
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from veil.life import life_metrics as metrics
from veil.life import phone_health
from veil.paths import atomic_write_bytes

ACTIVITY_FILE = 'phone-activity.json'
_lock = threading.Lock()
_DEVICE_ID = re.compile(r'[a-zA-Z0-9-]{8,64}')
_APPS = {'打开', '离开', '前台'}
_NAMES = _APPS | {'专注开启', '专注关闭', '连上WiFi', '断开WiFi', '蓝牙连接', '蓝牙断开', '到达', '离开地点'}
_LOCK_STATES = {'已锁定', '未锁定'}
_FLAGS = _LOCK_STATES | {'开始充电', '停止充电', '低电量开启', '低电量关闭'}


class PairingError(Exception):
    pass


def _reported_bool(value):
    text = str(value).strip().lower()
    if text in ('true', '1', 'yes', '是', '真', '已锁定'):
        return True
    if text in ('false', '0', 'no', '否', '假', '未锁定'):
        return False
    raise ValueError


def _lock_state(value):
    return '已锁定' if _reported_bool(value) else '未锁定'


def _parse(line, now, yesterday):
    stamp = now
    if '|' in line and not line.lstrip().startswith(('记录 ', '快照 ')):
        date, line = line.split('|', 1)
        moment = datetime.fromisoformat(date.strip())
        if moment.tzinfo is None:
            raise ValueError
        stamp = moment.timestamp()
        if not yesterday <= stamp <= now + 60:
            raise ValueError
    kind, _, value = line.strip().partition(' ')
    value = value.strip()
    if kind == '锁屏':
        return stamp, _lock_state(value), ''
    if kind == '离开' and not value:
        value = '前台'
    if kind in _NAMES:
        if not value or len(value) > 48 or not value.isprintable() or '|' in value:
            raise ValueError
    elif kind == '电量':
        parts = value.split()
        if len(parts) not in (1, 3):
            raise ValueError
        value = parts[0].removesuffix('%')
        if not re.fullmatch(r'[0-9]{1,3}', value) or int(value) > 100:
            raise ValueError
        value += '%'
        if len(parts) == 3:
            charging, plugged = map(_reported_bool, parts[1:])
            if charging:
                value += ' · 正在充电'
            elif plugged:
                value += ' · 已接入电源'
    elif kind in ('记录', '快照'):
        label, _, content = value.partition(' ')
        if kind == '快照' and stamp != now:
            raise ValueError
        limit = 4096 if kind == '快照' else 240
        if not label or len(label) > 32 or not content.strip() or len(content) > limit or not value.isprintable():
            raise ValueError
    elif kind == '位置':
        if not re.fullmatch(r'-?[0-9]{1,3}(?:[.][0-9]+)?[,， ] *-?[0-9]{1,3}(?:[.][0-9]+)?', value):
            raise ValueError
        lat, lon = map(float, re.split('[,， ]+', value))
        if abs(lat) > 90 or abs(lon) > 180:
            raise ValueError
        value = f'{lat:.6f}, {lon:.6f}'
    elif kind not in _FLAGS or value:
        raise ValueError
    return stamp, kind, value


def _valid_target(target):
    return isinstance(target, str) and _DEVICE_ID.fullmatch(target)


def _read(directory, now, *, settle=False):
    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = (midnight - timedelta(days=1)).timestamp()
    snapshot_start = (midnight - timedelta(days=6)).timestamp()
    try:
        data = json.loads((directory / ACTIVITY_FILE).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}, [], midnight.timestamp(), yesterday
    if (not isinstance(data, dict) or not isinstance(data.get('events'), list)
            or not isinstance(data.get('nonce'), str) or not re.fullmatch('[0-9a-f]{32}', data['nonce'])
            or 'wifi' in data and not _valid_target(data['wifi'])):
        raise ValueError
    pwa = data.get('pwa', [])
    if not isinstance(pwa, list) or any(not isinstance(row, list) or len(row) != 3
            or type(row[0]) not in (int, float) or row[1] not in ('app', 'chat', 'hidden')
            or not _valid_target(row[2]) for row in pwa):
        raise ValueError
    rows = []
    for row in data['events']:
        if not (isinstance(row, list) and len(row) == 3 and type(row[0]) in (int, float)
                and isinstance(row[1], str) and isinstance(row[2], str)):
            raise ValueError
        if row[1]=='快照' and ('睡眠心率样本' in row[2] or re.search(r'\d{1,2}:\d\d\s*\|',row[2])):
            row[2]=re.split(r'睡眠心率样本|；[^；]*\d{1,2}:\d\d\s*\|',row[2],maxsplit=1)[0].strip(' ；')
            if '|' in row[2]:
                row[2]=row[2].partition(' ')[0]+' 原始样本已清除'
            if settle:
                data['_pruned']=True
        earliest = snapshot_start if row[1] == '快照' else yesterday
        if earliest <= row[0] <= now + 60:
            rows.append(tuple(row))
    kept=[row for row in pwa if yesterday <= row[0] <= now + 60]
    if len(rows)!=len(data['events']) or len(kept)!=len(pwa):
        original = [tuple(row) for row in data['events']]
        if settle:
            _settle_usage(directory,data,original,now)
            data['_pruned']=True
        else:
            data['_unsettled']=True
        _retain_boundary(data,original,yesterday,kept)
    if 'pwa' in data:
        data['pwa']=kept
    return data, rows, midnight.timestamp(), yesterday


def _observations(events):
    # Derive transitions in event order so late uploads cannot invent an unlock.
    last_lock = None
    for stamp, kind, value in events:
        if kind in _LOCK_STATES:
            if value == 'baseline':
                last_lock = None
            if last_lock == kind:
                continue
            label = '已解锁' if kind == '未锁定' and (last_lock == '已锁定' or value == 'change') else kind
            last_lock = kind
            kind, value = '锁屏采样', '手机' + label
        yield stamp, kind, value


def _clock(stamp):
    return datetime.fromtimestamp(stamp).strftime('%H:%M:%S')


def _duration(seconds):
    if seconds < 120:
        return f'{int(seconds)} 秒'
    hours, minutes = divmod(int(seconds) // 60, 60)
    return (f'{hours} 小时' if hours else '') + (f'{minutes} 分' if minutes else '')


def _sessions(events):
    """Keep named exits exact. A foreground-exit trigger carries no source app."""
    starts, exits = {}, {}
    current = previous = None
    for index, (stamp, kind, value) in enumerate(events):
        if kind == '锁屏采样' and value == '手机已锁定':
            # Keep explicit app-name matches, but never infer a foreground exit across a lock.
            current = previous = None
        elif kind == '打开':
            previous, current = current, index
            starts[value] = index
        elif kind == '离开':
            if value == '前台':
                if current is None:
                    continue
                # iOS may deliver the next launch just before the exit from the old app.
                late = previous is not None and stamp - events[current][0] <= 1
                start = previous if late else current
                if starts.get(events[start][2]) == start:
                    starts.pop(events[start][2])
            else:
                start = starts.pop(value, None)
            if start is not None:
                exits[index] = start
                if start == current:
                    current = None
                previous = None
    return starts, exits


def _interval(events, start, stamp, inferred):
    label = '按前台切换估算' if inferred else '打开到离开间隔'
    return f'{label} {_duration(stamp - events[start][0])}'


def _battery_display(value):
    return '🔋 ' + value.replace(' · 正在充电', ' ⚡ 正在充电').replace(' · 已接入电源', ' 🔌 已接入电源')


def _app_battery(events):
    # The App and its battery sample are adjacent lines of one timed report.
    return {i: _battery_display(events[i + 1][2]) for i, (stamp, kind, _) in enumerate(events[:-1])
            if kind == '打开' and events[i + 1][:2] == (stamp, '电量')}


def _timeline(events, midnight, app=None):
    """Fold each interval once, then project both local days from the same matched events."""
    yesterday_start = (datetime.fromtimestamp(midnight) - timedelta(days=1)).timestamp()
    events = list(_observations(row for row in events if row[0] >= yesterday_start))
    starts, exits = _sessions(events)
    battery = _app_battery(events)
    latest = next((i for i in reversed(range(len(events))) if events[i][1] in _APPS), None)
    today, yesterday = {}, {}
    for index, (stamp, kind, value) in enumerate(events):
        if index - 1 in battery:
            continue
        start = exits.get(index)
        inferred = start is not None and value == '前台'
        if inferred:
            value = events[start][2]
        if app and (kind not in _APPS or value != app):
            continue
        day = yesterday if stamp < midnight else today
        if kind in ('记录', '快照'):
            label, _, content = value.partition(' ')
            detail = content if kind == '记录' else '已更新，按名称和日期查询详情'
            day[index] = dict(title=label, time=_clock(stamp), kind=kind, detail=detail)
            continue
        if start is None:
            day[index] = dict(title=_battery_display(value) if kind == '电量' else value or kind,
                              time=_clock(stamp), kind=kind, detail=battery.get(index, ''))
            continue
        opened = events[start][0]
        prefix = ''
        if opened < midnight <= stamp:
            yesterday[start]['detail'] = ' · '.join(filter(None, (battery.get(start), f'次日 {_clock(stamp)} 离开')))
            prefix = '昨日 '
        else:
            del day[start]
        day[index] = dict(title=value, time=f'{prefix}{_clock(opened)}–{_clock(stamp)}',
                          detail=' · '.join(filter(None, (battery.get(start), _interval(events, start, stamp, inferred)))),
                          kind='打开 → 离开')
    for start in starts.values():
        row = today.get(start) or yesterday.get(start)
        if row:
            row['detail'] = ' · '.join(filter(None, (battery.get(start), '未收到离开记录')))
            if start == latest and start in yesterday:
                today[start] = dict(row, time='昨日 ' + row['time'])
    return {'today': [today[i] for i in sorted(today, reverse=True)], 'yesterday': list(reversed(yesterday.values()))}


def _union_seconds(intervals):
    total = 0
    end = 0
    for left, right in sorted(intervals):
        total += max(0, right - max(left, end))
        end = max(end, right)
    return round(total)


def _retain_boundary(data,events,cutoff,kept):
    # Keep only the part of a completed interval inside the retained two days.
    if data.get('boundary',{}).get('at')==cutoff:
        return
    raw=list(_observations(events))
    _,exits=_sessions(raw)
    apps=[[raw[i][2],raw[j][0]] for j,i in exits.items() if raw[i][0]<cutoff<raw[j][0]]
    sessions={r[2] for r in kept}
    previous={sid:mode for at,mode,sid in data.get('pwa',[]) if at<cutoff and sid in sessions}
    if apps or previous:
        data['boundary']={'at':cutoff,'apps':apps,'previous':previous}
    else:
        data.pop('boundary',None)


def _pwa_intervals(data, start, end):
    boundary=data.get('boundary',{})
    previous = {sid:(boundary['at'],mode) for sid,mode in boundary.get('previous',{}).items()}
    app, chat = [], []
    opens = 0
    for stamp, view, session in data.get('pwa', []):
        if start <= stamp < end and view != 'hidden' and previous.get(session, (0, 'hidden'))[1] == 'hidden':
            opens += 1
        if session in previous:
            earlier, mode = previous[session]
            left, right = max(start, earlier), min(end, stamp)
            if mode != 'hidden' and left < right:
                app.append((left, right))
                if mode == 'chat':
                    chat.append((left, right))
        previous[session] = (stamp, view)
    return app, chat, opens


def daily_phone_stats(data, events, start, end, *, with_total=False):
    events = list(_observations(events))
    opens = Counter(value for stamp, kind, value in events if kind == '打开' and start <= stamp < end)
    _, exits = _sessions(events)
    intervals = defaultdict(list)
    boundary=data.get('boundary',{})
    for name,right in boundary.get('apps',[]):
        if max(start,boundary['at'])<min(end,right):
            intervals[name].append((max(start,boundary['at']),min(end,right)))
    for close, opened in exits.items():
        left, right = max(start, events[opened][0]), min(end, events[close][0])
        if left < right:
            intervals[events[opened][2]].append((left, right))
    pwa_app, pwa_chat, pwa_opens = _pwa_intervals(data, start, end)
    if pwa_opens or pwa_app:
        # The same foreground visit may be reported by both sources.
        intervals['VEIL'].extend(pwa_app)
        opens['VEIL'] = max(opens['VEIL'], pwa_opens)
    apps = [{'name': name, 'opens': opens[name], 'seconds': _union_seconds(intervals[name]) if name in intervals else None}
            for name in sorted(opens.keys() | intervals.keys())]
    apps.sort(key=lambda row: (-(row['seconds'] or 0), -row['opens'], row['name']))
    result = {'apps': apps, 'longest': next((row for row in apps if row['seconds']), None),
            'most_opened': max((row for row in apps if row['opens']), key=lambda row: row['opens'], default=None),
            'veil_seconds': _union_seconds(pwa_app), 'chat_seconds': _union_seconds(pwa_chat),
            'veil_opens': pwa_opens}
    if with_total:
        result['recorded_seconds']=_union_seconds(pair for ranges in intervals.values() for pair in ranges)
    return result


PHONE_TOOL = {
    'type': 'function',
    'function': {
        'name': 'check_phone',
        'description': (
            '查看 {user_name} 手机上报，非实时。默认最近3条 App、电量等，stats 查使用排名。'
            'topic 查记录或7天快照（睡眠、心率步数、位置天气），day 展开一天。'
            'summary 查长期睡眠（含夜醒次数和时长）、心率、步数、使用情况和前期对比，period 或日期范围，limit 翻日值。'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'view': {'type': 'string', 'enum': ['recent', 'stats', 'summary']},
                'day': {'type': 'string', 'description': 'today、yesterday；快照可用 recent 或 YYYY-MM-DD'},
                'app': {'type': 'string'},
                'topic': {'type': 'string', 'description': '睡眠/步数/心率/使用情况或记录名'},
                'period': {
                    'type': 'string',
                    'enum': ['7d', '30d', 'this_week', 'last_week', 'this_month', 'last_month'],
                },
                'date_from': {'type': 'string'},
                'date_to': {'type': 'string'},
                'compare': {'type': 'string', 'enum': ['steps', 'usage'], 'description': '对照睡眠与前一天数据'},
                'offset': {'type': 'integer'},
                'limit': {'type': 'integer'},
            },
        },
    },
}


def _snapshot_summary(topic, content):
    if topic in ('步数', '心率', '心率步数', '位置天气') and len(content) <= 120:
        return content
    if topic not in ('健康', '睡眠'):
        return '已更新'
    fields = [
        part.strip()
        for part in content.split('；')
        if part.strip().startswith(('今日步数', '最近心率', '睡眠心率')) and len(part.strip()) <= 80
    ]
    parsed = phone_health.legacy_sleep(content)
    info = parsed[1] if parsed else phone_health.text_sleep(content)
    if 'seconds' in info:
        awake = (
            f'夜间清醒 {info["awakenings"]} 次，共 {_duration(info["night_awake"])}'
            if 'awakenings' in info
            else '清醒次数未知'
        )
        fields.insert(0, f'已记录睡眠 {_duration(info["seconds"])}，{awake}')
    elif 'incomplete' in info:
        fields.insert(0, info['incomplete'])
    return '；'.join(fields) or '已更新，详见单日'


def _snapshot_history(events, topic, day, now, offset, limit):
    if day in ('today', 'yesterday'):
        day = (datetime.fromtimestamp(now) - timedelta(days=day == 'yesterday')).date().isoformat()
    index = day in ('', 'recent')
    record_day = datetime.fromtimestamp(now).date().isoformat() if index else day
    lines = []
    for stamp, kind, value in reversed(events):
        if kind not in ('记录', '快照'):
            continue
        label, _, content = value.partition(' ')
        moment = datetime.fromtimestamp(stamp)
        if label != topic:
            continue
        if kind == '记录' and moment.date().isoformat() == record_day:
            lines.append(f'{moment:%Y-%m-%d %H:%M:%S} 记录 {label}（{content}）')
        elif kind == '快照' and (index or moment.date().isoformat() == day):
            detail = _snapshot_summary(topic, content) if index else content
            lines.append(f'{moment:%Y-%m-%d %H:%M:%S} 快照 {detail}')
    header = f'{topic} · 最近7个自然日，按日期展开详情（day=YYYY-MM-DD）' if index else f'{topic} · {day} 的上报记录'
    if offset + limit < len(lines):
        header += f' · 下一页 offset={offset + limit}'
    return header, '\n'.join(lines[offset : offset + limit]) or '没有符合条件的上报记录。'


def phone_query_summary(args):
    if not isinstance(args, dict):
        return 'check_phone'
    topic = args.get('topic')
    labels = {'心率步数': '心率与步数', '位置天气': '位置与天气'}
    if isinstance(topic, str):
        if topic.strip() in metrics.TOPICS:
            return metrics.NAMES[metrics.TOPICS[topic.strip()]]
        if topic.strip() in labels:
            return labels[topic.strip()]
    return '使用统计' if args.get('view') == 'stats' else 'check_phone'


def query_history(directory, args):
    from veil.core.facts import wrap_untrusted_tool_data

    name = phone_query_summary(args)
    if not isinstance(args, dict) or not args.keys() <= PHONE_TOOL['function']['parameters']['properties'].keys():
        return '查询参数不支持。', '被拒绝', name
    view, day, app = args.get('view', 'recent'), args.get('day', ''), args.get('app', '')
    topic = args.get('topic', '')
    offset, limit = args.get('offset', 0), args.get('limit', 3)
    if view == 'summary':
        if 'day' in args or not isinstance(app, str):
            return '统计请使用 period 或 date_from 和 date_to。', '被拒绝', name
        if not (directory / ACTIVITY_FILE).is_file():
            return '手机活动感知未配对或已停用。', '被拒绝', name
        try:
            summary = metrics.summary(directory, args, datetime.fromtimestamp(time.time()).date())
        except (ValueError, OverflowError) as exc:
            return str(exc), '被拒绝', name
        except OSError:
            return '生活统计读取失败。', '出错', name
        return (
            wrap_untrusted_tool_data(
                'phone_activity', '生活统计，缺测不计为零', json.dumps(summary, ensure_ascii=False)
            ),
            '成功',
            name,
        )
    if (
        args.keys() & {'date_from', 'date_to', 'period', 'compare'}
        or view not in ('recent', 'stats')
        or not isinstance(day, str)
        or not isinstance(app, str)
        or not isinstance(topic, str)
        or topic
        and (app or view == 'stats')
        or type(offset) is not int
        or offset < 0
        or type(limit) is not int
        or not 1 <= limit <= 20
    ):
        return '请选择今天或昨天、应用名或自定义记录名称、非负偏移量和 1–20 条记录。', '被拒绝', name
    topic = topic.strip()
    if day not in ('', 'today', 'yesterday') and (
        not topic or view == 'stats' or day != 'recent' and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day)
    ):
        return '请选择今天、昨天，或指定快照名称及日期。', '被拒绝', name
    if day not in ('', 'recent', 'today', 'yesterday'):
        try:
            metrics.day_of(day)
        except ValueError:
            return '日期无效。', '被拒绝', name
    try:
        now = time.time()
        data, events, midnight, yesterday = _read(directory, now)
    except (OSError, ValueError):
        return '手机活动记录读取失败。', '出错', name
    if not data:
        return '手机活动感知未配对或已停用。', '被拒绝', name
    if topic:
        header, body = _snapshot_history(events, topic, day, now, offset, args.get('limit', 7))
        if topic in metrics.TOPICS and (directory / metrics.DB_NAME).is_file():
            today = datetime.fromtimestamp(now).date()
            if day in ('today', 'yesterday'):
                day = str(today - timedelta(days=day == 'yesterday'))
            dates = {'period': '7d'} if day in ('', 'recent') else {'date_from': day, 'date_to': day}
            try:
                daily = metrics.summary(
                    directory, dict(topic=topic, offset=offset, limit=args.get('limit', 7), **dates), today
                )
            except (ValueError, OSError) as exc:
                return str(exc), '出错' if isinstance(exc, OSError) else '被拒绝', name
            if daily['rows']:
                short_days = [{k: v for k, v in row.items() if k not in ('segments', 'apps')} for row in daily['rows']]
                entries = daily['rows'] if 'date_from' in dates else short_days
                body = (
                    ('' if body == '没有符合条件的上报记录。' else body + '\n')
                    + '日记录 '
                    + json.dumps(entries, ensure_ascii=False)
                )
        return wrap_untrusted_tool_data('phone_activity', header, body), '成功', name
    day = day or 'today'
    if view == 'stats':
        start, end = (midnight, now) if day == 'today' else (yesterday, midnight)
        stats = daily_phone_stats(data, events, start, end)
        stats['apps'] = [row for row in stats['apps'] if not app.strip() or row['name'] == app.strip()][
            offset : offset + limit
        ]
        header = f'{day} · recorded completed intervals only, not system Screen Time; seconds'
        return wrap_untrusted_tool_data('phone_activity', header, json.dumps(stats, ensure_ascii=False)), '成功', name
    rows = _timeline(events, midnight, app.strip())[day]
    # Snapshot notices never displace the most recent ordinary activity.
    ordinary = [row for row in rows if row['kind'] != '快照']
    if ordinary:
        rows = ordinary
    header = ('昨天' if day == 'yesterday' else '今天') + f' · 倒序共 {len(rows)} 条，间隔不等于使用时长'
    if offset + limit < len(rows):
        header += f' · 下一页 offset={offset + limit}'
    lines = []
    for row in rows[offset : offset + limit]:
        label = row['title']
        if label != row['kind'] and row['kind'] != '打开 → 离开':
            label = f'{row["kind"]} {label}'
        lines.append(f'{row["time"]} {label}' + (f'（{row["detail"]}）' if row['detail'] else ''))
    return (
        wrap_untrusted_tool_data('phone_activity', header, '\n'.join(lines) or '没有符合条件的上报记录。'),
        '成功',
        name,
    )


def activity_revision(directory):
    try:
        db = directory / metrics.DB_NAME
        revision = db.stat().st_mtime_ns if db.exists() else 0
        return f'{(directory / ACTIVITY_FILE).stat().st_mtime_ns}-{revision}-{datetime.now().date()}'
    except FileNotFoundError:
        return ''
    except OSError:
        return None


def wifi_target(directory):
    try:
        data, *_ = _read(directory, time.time())
    except (OSError, ValueError):
        return None
    return data.get('wifi')


def verify_report_key(token, key):
    if not key:
        raise PairingError('没有收到 X-Token，请检查快捷指令的头部名称。')
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', key):
        raise PairingError('X-Token 应为 43 个字符，请检查是否粘贴了完整配对码。')
    if not token or not hmac.compare_digest(key, token):
        raise PairingError('配对码与当前设备不匹配或已停用。')


def _retained_events(directory, events):
    # Apply the same deletion choices to late legacy snapshots and daily measurements.
    with metrics.database(directory) as db:
        if db is None:
            return events
        settings = metrics.prefs(db)
        kept = []
        for stamp, kind, value in events:
            if kind == '快照':
                topic, _, content = value.partition(' ')
                names = {
                    '睡眠': ['sleep'],
                    '健康': ['sleep', 'steps', 'heart'],
                    '心率步数': ['heart', 'steps'],
                    '步数': ['steps'],
                    '心率': ['heart'],
                }.get(topic, [])
                day = str(datetime.fromtimestamp(stamp).date())
                days = {k: day for k in names}
                if 'sleep' in names:
                    parsed = phone_health.legacy_sleep(content)
                    if parsed:
                        day, info = parsed
                        days['sleep'] = day
                        if any(
                            metrics.excluded(db, settings, 'sleep', opt['end'][:10]) for opt in info.get('choices', [])
                        ):
                            continue
                if 'steps' in names or 'heart' in names:
                    days.update({k: d for k, d, _ in phone_health.legacy_activity(content)})
                if any(metrics.excluded(db, settings, k, d) for k, d in days.items()):
                    continue
                if topic == '睡眠' and metrics.excluded(db, settings, 'heart', day):
                    value = (
                        topic + ' ' + '；'.join(v for v in content.split('；') if not v.strip().startswith('睡眠心率'))
                    )
                    if not value.partition(' ')[2]:
                        continue
            kept.append((stamp, kind, value))
        return kept


def _merge_report(events, report, locked, now, midnight, yesterday):
    if isinstance(report, (bool, int)):
        report = _lock_state(report)
    lines = report.splitlines() if isinstance(report, str) else []
    if not lines or len(lines) > 2048:
        raise ValueError
    if any(line.strip().startswith('快照 ') for line in lines):
        lines = list(phone_health.snapshot_lines(lines, _NAMES | _FLAGS | {'锁屏', '电量', '位置', '记录'}))
    if locked is not None:
        lines.append(_lock_state(locked))
    if not 1 <= len(lines) <= 128:
        raise ValueError
    # Match earlier uploads without erasing distinct events in a single batch.
    existing = Counter(events)
    for line in lines:
        row = _parse(line, now, yesterday)
        if row[1] == '快照':
            label = row[2].partition(' ')[0]
            events[:] = [
                old
                for old in events
                if not (old[0] >= midnight and old[1] == '快照' and old[2].partition(' ')[0] == label)
            ]
            events.append(row)
        elif existing[row]:
            existing[row] -= 1
        else:
            events.append(row)


def _settle_usage(directory, data, events, now):
    if not (directory / metrics.DB_NAME).is_file():
        return
    with metrics.database(directory) as db:
        prefs = metrics.prefs(db)
    if 'usage' not in prefs['enabled']:
        return
    stamps = [at for at, kind, _ in events if kind in ('打开', '离开')]
    stamps.extend(at for at, _, _ in data.get('pwa', []))
    for day in sorted({datetime.fromtimestamp(at).date() for at in stamps}):
        start = datetime.combine(day, datetime.min.time())
        right = (start + timedelta(days=1)).timestamp()
        stats = daily_phone_stats(data, events, start.timestamp(), min(right, now), with_total=True)
        metrics.record_usage(directory, str(day), stats, now, right <= now)


def _migrate_metrics(root, events, now):
    if not (root / metrics.DB_NAME).is_file():
        return
    with metrics.database(root, write=True) as db:
        s = metrics.prefs(db)
        if s['paused']:
            return
        updated = False
        for at, kind, value in events:
            if kind != '快照':
                continue
            topic, _, content = value.partition(' ')
            observed = datetime.fromtimestamp(at).astimezone()
            if topic == '睡眠':
                parsed = phone_health.legacy_sleep(content)
                if not parsed:
                    continue
                day, info = parsed
                if any(metrics.excluded(db, s, 'sleep', opt['end'][:10]) for opt in info.get('choices', [])):
                    continue
                if (
                    info.get('choices')
                    and db.execute(
                        """SELECT 1 FROM daily WHERE metric='sleep' AND source='legacy'
                           AND version=? AND json_extract(body,'$.batch_day')=?""",
                        (observed.timestamp(), day),
                    ).fetchone()
                ):
                    continue
                if any(phone_health.instant(item[1]).timestamp() > at + 60 for item in info['segments']):
                    continue
                if 'heart' not in s['enabled'] or metrics.excluded(db, s, 'heart', day):
                    info.pop('sleep_hr', None)
                rows = [('sleep', day, info)]
            elif topic in ('心率步数', '步数', '心率'):
                rows = phone_health.legacy_activity(content)
            else:
                continue
            for metric, day, body in rows:
                if metric not in s['enabled'] or day > str(observed.date()) or metrics.excluded(db, s, metric, day):
                    continue
                prior = db.execute("SELECT version,body FROM daily WHERE metric=? AND day=? AND source='legacy'",
                                   (metric, day)).fetchone()
                if prior and (prior['version'] >= observed.timestamp() or json.loads(prior['body']).get('confirmed')):
                    continue
                complete = (
                    metric == 'sleep' and 'choices' not in body or metric == 'steps' and day < str(observed.date())
                )
                if metrics.upsert(db, metric, day, 'legacy', observed, complete, body, now) in ('added', 'updated'):
                    updated = True
        if updated:
            _finish_sync(db, now)


def _finish_sync(db, now):
    from veil.life.life_care import evaluate

    metrics.save(db, 'last_sync', now)
    metrics.save(db, 'last_error', None)
    evaluate(db, datetime.fromtimestamp(now).astimezone())


def _manage(directory, body, now, events):
    from veil.life import life_care

    today = datetime.fromtimestamp(now).date()
    action = body['action']
    if action == 'metrics_main':
        return metrics.confirm_sleep(directory, body, today)
    if action == 'metrics_query':
        return metrics.summary(directory, body, today, mobile=True)
    if action == 'snapshots':
        rows = [
            {'day': str(datetime.fromtimestamp(stamp).date()), 'topic': value.partition(' ')[0]}
            for stamp, kind, value in reversed(events)
            if kind == '快照'
        ]
        return {'rows': rows}
    if action == 'snapshot':
        topic, day = body.get('topic'), body.get('day')
        if day in ('today', 'yesterday'):
            day = str(today - timedelta(days=day == 'yesterday'))
        if not isinstance(topic, str) or metrics.day_of(day) > today:
            raise ValueError('快照名称或日期不正确')
        return {'detail': _snapshot_history(events, topic, day, now, 0, 20)[1]}
    if action == 'care':
        return life_care.manage(directory, body, datetime.fromtimestamp(now).astimezone())
    if action != 'metrics_info':
        with metrics.database(directory, write=True) as db:
            metrics.configure(db, body, today)
        if action == 'metrics_settings':
            _migrate_metrics(directory, events, now)
    return life_care.info(directory, datetime.fromtimestamp(now).astimezone())


def maintain(directory):
    with _lock:
        now = time.time()
        data, events, *_ = _read(directory, now, settle=True)
        if data:
            metrics.prune(directory, datetime.fromtimestamp(now).date())
            _settle_usage(directory, data, events, now)
            _migrate_metrics(directory, events, now)
        if data and data.pop('_pruned', False):
            _save(directory, data, events)


def _save(directory, data, events):
    data.pop('_pruned', None)
    data['events'] = sorted(events, key=lambda row: row[0])
    atomic_write_bytes(directory / ACTIVITY_FILE, json.dumps(data, ensure_ascii=False).encode())


def record_wifi_lock(directory, target, locked, *, baseline=False):
    with _lock:
        now = time.time()
        data, events, *_ = _read(directory, now, settle=True)
        if not target or data.get('wifi') != target or type(locked) is not bool:
            raise PairingError('无线锁屏感知已停用。')
        if metrics.paused(directory):
            return
        kind = _lock_state(locked)
        if baseline and next((row[1] for row in reversed(events) if row[1] in _LOCK_STATES), None) == kind:
            return
        events.append((now, kind, 'baseline' if baseline else 'change'))
        _save(directory, data, events)


def activity(
    directory,
    action,
    *,
    device,
    key='',
    report='',
    locked=None,
    target=None,
    view=None,
    session=None,
    observed_at=None,
    body=None,
):
    with _lock:
        path = directory / ACTIVITY_FILE
        if action == 'disable':
            metrics.clear(directory, time.time())
            path.unlink(missing_ok=True)
            return {'rows': []}
        now = time.time()
        try:
            data, events, midnight, yesterday = _read(directory, now, settle=action not in ('clear', 'report'))
        except ValueError:
            if action in ('list', 'stats'):
                return {'damaged': True, 'rows': []}
            if action not in ('clear', 'pair'):
                raise
            data, events, midnight = {}, [], now
        if action in (
            'metrics_main',
            'metrics_settings',
            'metrics_delete',
            'metrics_restore',
            'metrics_query',
            'metrics_info',
            'snapshot',
            'snapshots',
            'care',
        ):
            if not data:
                raise PairingError('请先配对手机')
            if action == 'metrics_delete':
                kind, day = body.get('metric'), body.get('day')
                if not isinstance(kind, str) or ('day' in body and not isinstance(day, str)):
                    raise ValueError('请选择有效的删除范围')
            result = _manage(directory, body, now, events)
            if action == 'metrics_delete':
                events = _retained_events(directory, events)
                if kind == 'usage':

                    def selected(stamp):
                        return not day or str(datetime.fromtimestamp(stamp).date()) == day

                    events = [row for row in events if row[1] not in _APPS or not selected(row[0])]
                    data['pwa'] = [row for row in data.get('pwa', []) if not selected(row[0])]
                    if 'boundary' in data and selected(data['boundary']['at']):
                        data.pop('boundary')
            if action == 'metrics_delete' or data.get('_pruned'):
                _save(directory, data, events)
            return result
        if action == 'stats':
            return {'paired': bool(data), 'stats': daily_phone_stats(data, events, midnight, now) if data else None}
        if action == 'pwa_view':
            if metrics.paused(directory):
                return {'ok': False}
            if (
                view not in ('app', 'chat', 'hidden')
                or not _valid_target(session)
                or type(observed_at) not in (int, float)
                or not yesterday <= observed_at <= now + 60
            ):
                raise ValueError
            if not data:
                return {'ok': False}
            samples = [row for row in data.get('pwa', []) if yesterday <= row[0] <= now + 60]
            sample = [observed_at, view, session]
            if sample not in samples:
                data['pwa'] = sorted([*samples, sample], key=lambda row: row[0])
                _save(directory, data, events)
                _settle_usage(directory, data, events, now)
            return {'ok': True}
        if action == 'pair':
            data = {**{k: data[k] for k in ('boundary', 'pwa') if k in data}, 'nonce': secrets.token_hex(16)}
        elif action == 'wifi_on':
            if not data or not _valid_target(target):
                raise PairingError('请先配对这台 iPhone。')
            data['wifi'] = target
        elif action == 'wifi_off':
            data.pop('wifi', None)
        elif action == 'clear':
            metrics.clear(directory, now)
            if not data:
                path.unlink(missing_ok=True)
            events = []
            data.pop('pwa', None)
            data.pop('boundary', None)
        elif action not in ('list', 'report'):
            raise ValueError

        token = None
        if data:
            # Derive on demand. Only the authenticated phone sees the reporting key.
            scope = f'phone-report:{directory.name}:{data["nonce"]}'.encode()
            token = base64.urlsafe_b64encode(hmac.digest(device.encode(), scope, 'sha256')).decode().rstrip('=')
        if action == 'report':
            verify_report_key(token, key)
            if body and 'metrics' in body:
                if set(body) != {'metrics'}:
                    raise ValueError('指标和普通活动请分批上报')
                try:
                    with metrics.database(directory, write=True) as db:
                        result = metrics.ingest(db, body['metrics'], now)
                        _finish_sync(db, now)
                        return result
                except ValueError:
                    with metrics.database(directory, write=True) as db:
                        metrics.save(db, 'last_error', '上报未保存，请检查日期、来源和单位')
                    raise
            if body and 'sync' in body:
                if set(body) != {'sync'}:
                    raise ValueError('同步进度需单独请求')
                return metrics.sync_plan(directory, body['sync'], datetime.fromtimestamp(now).date())
            if metrics.paused(directory):
                raise ValueError('手机采集已暂停')
            if data.pop('_unsettled', False):
                data, events, midnight, yesterday = _read(directory, now, settle=True)
            _merge_report(events, report, locked, now, midnight, yesterday)
            if isinstance(report, str) and '快照 ' in report:
                filtered = _retained_events(directory, events)
                if len(filtered) != len(events):
                    raise ValueError('该日期已删除，需先允许重新导入')
                events = filtered
            _save(directory, data, events)
            _settle_usage(directory, data, events, now)
            if isinstance(report, str) and '快照 ' in report:
                _migrate_metrics(directory, events, now)
            return {'ok': True}
        if (action != 'list' or data.get('_pruned')) and data:
            _save(directory, data, events)
        days = _timeline(events, midnight)
        return {'key': token, 'wifi': bool(data.get('wifi')), 'rows': days['today'], 'yesterday': days['yesterday']}
