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
from itertools import chain

from veil.life import life_metrics as metrics
from veil.life import phone_health, phone_snapshots, watch_pulse
from veil.paths import atomic_write_bytes

ACTIVITY_FILE = 'phone-activity.json'
METRIC_ACTIONS = (
    'metrics_main',
    'metrics_settings',
    'metrics_delete',
    'metrics_restore',
    'metrics_query',
    'metrics_info',
    'snapshot',
    'snapshots',
    'care',
)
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


def _read(directory, now):
    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = (midnight - timedelta(days=1)).timestamp()
    snapshot_start = (midnight - timedelta(days=6)).timestamp()
    try:
        data = json.loads((directory / ACTIVITY_FILE).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}, [], midnight.timestamp(), yesterday, None
    if (not isinstance(data, dict) or not isinstance(data.get('events'), list)
            or not isinstance(data.get('nonce'), str) or not re.fullmatch('[0-9a-f]{32}', data['nonce'])
            or any(k in data and not _valid_target(data[k]) for k in ('wifi', 'pulse', 'pulse_rev'))):
        raise ValueError
    pwa = data.get('pwa', [])
    if not isinstance(pwa, list) or any(
        not isinstance(row, list)
        or len(row) != 3
        or type(row[0]) not in (int, float)
        or row[1] not in ('app', 'chat', 'hidden')
        or not _valid_target(row[2])
        for row in pwa
    ):
        raise ValueError
    rows = []
    for row in data['events']:
        if not (
            isinstance(row, list)
            and len(row) == 3
            and type(row[0]) in (int, float)
            and isinstance(row[1], str)
            and isinstance(row[2], str)
        ):
            raise ValueError
        if row[1] == '快照' and ('睡眠心率样本' in row[2] or re.search(r'\d{1,2}:\d\d\s*\|', row[2])):
            row[2] = re.split(r'睡眠心率样本|；[^；]*\d{1,2}:\d\d\s*\|', row[2], maxsplit=1)[0].strip(' ；')
            if '|' in row[2]:
                row[2] = row[2].partition(' ')[0] + ' 原始样本已清除'
            data['_pruned'] = True
        earliest = snapshot_start if row[1] == '快照' else yesterday
        if earliest <= row[0] <= now + 60:
            rows.append(tuple(row))
    kept = [row for row in pwa if yesterday <= row[0] <= now + 60]
    expired = None
    if len(rows) != len(data['events']) or len(kept) != len(pwa):
        # Readers see only the retained window. Writers settle the original before discarding it.
        expired = data.copy()
        data['_pruned'] = True
        _retain_boundary(data, data['events'], yesterday, kept)
    if 'pwa' in data:
        data['pwa'] = kept
    return data, rows, midnight.timestamp(), yesterday, expired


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


def _sessions(events):
    """Keep named exits exact. A foreground-exit trigger carries no source app."""
    starts, exits, across_lock = {}, {}, set()
    last_lock = -1
    current = previous = None
    for index, (stamp, kind, value) in enumerate(events):
        if kind == '暂停采集':
            starts.clear()
            current = previous = None
        elif kind == '锁屏采样' and value == '手机已锁定':
            last_lock = index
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
                if start < last_lock:
                    across_lock.add(index)
                if start == current:
                    current = None
                previous = None
    return starts, exits, across_lock


def _interval(events, start, stamp, inferred):
    label = '按前台切换估算' if inferred else '打开到离开间隔'
    return f'{label} {phone_snapshots.duration(stamp - events[start][0])}'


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
    starts, exits, across_lock = _sessions(events)
    battery = _app_battery(events)
    latest = next((i for i in reversed(range(len(events))) if events[i][1] in _APPS), None)
    today, yesterday = {}, {}
    for index, (stamp, kind, value) in enumerate(events):
        if kind == '暂停采集' or index - 1 in battery:
            continue
        start = exits.get(index)
        inferred = start is not None and value == '前台'
        if inferred:
            value = events[start][2]
        if app and (kind not in _APPS or value != app):
            continue
        day = yesterday if stamp < midnight else today
        if kind == '日记录':
            label, day_key = value.split()
            day[index] = dict(title=label, time=_clock(stamp), kind='快照', day=day_key,
                              detail=f'{day_key} 的日记录 · 按接收时间显示')
            continue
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
        interval = _interval(events, start, stamp, inferred)
        if index in across_lock:
            interval += ' · 跨锁屏，未计入使用统计'
        prefix = ''
        if opened < midnight <= stamp:
            yesterday[start]['detail'] = ' · '.join(filter(None, (battery.get(start), f'次日 {_clock(stamp)} 离开')))
            prefix = '昨日 '
        else:
            del day[start]
        day[index] = dict(title=value, time=f'{prefix}{_clock(opened)}–{_clock(stamp)}',
                          detail=' · '.join(filter(None, (battery.get(start), interval))),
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


def _visits(events):
    _, exits, across_lock = _sessions(events)
    for close, opened in exits.items():
        if close not in across_lock:
            left, _, name = events[opened]
            yield name, left, events[close][0]


def _retain_boundary(data, events, cutoff, kept, *, before=False):
    """Preserve only the retained side of completed visits, for expiry and deletion alike."""
    boundary = data.get('boundary', {})
    if not before and boundary.get('at', 0) >= cutoff:
        return
    visits = [r for r in _visits(list(_observations(events))) if r[1] < cutoff <= r[2]]
    samples = data.get('pwa', [])
    sessions = {r[2] for r in kept}
    if before:
        if boundary.get('at') == cutoff:
            data.pop('boundary')
            return
        closed = [[name, left, cutoff] for name, left, _ in visits]
        hidden = [[cutoff, 'hidden', sid] for sid in sessions & {r[2] for r in samples if r[0] >= cutoff}]
        if closed or hidden:
            boundary.setdefault('at', (datetime.fromtimestamp(cutoff) - metrics.DAY).timestamp())
            boundary.setdefault('closed', []).extend(closed)
            boundary['hidden'] = hidden
            data['boundary'] = boundary
    else:
        previous = {sid: mode for at, mode, sid in samples if at < cutoff and sid in sessions}
        closed = [[name, cutoff, right] for name, _, right in visits if right > cutoff]
        data.pop('boundary', None)
        if closed or previous:
            data['boundary'] = dict(at=cutoff, closed=closed, previous=previous)


def _delete_usage(data, events, day, today):
    if day and day < str(today - metrics.DAY):
        return
    midnight = datetime.combine(today, datetime.min.time()).timestamp()

    def keep(row):
        return day and (row[0] < midnight) == (day == str(today))

    kept = [r for r in data.get('pwa', []) if keep(r)]
    if day:
        _retain_boundary(data, events, midnight, kept, before=day == str(today))
    else:
        data.pop('boundary', None)
    data['pwa'] = kept
    events[:] = [r for r in events if r[1] not in _APPS or keep(r)]


def _pwa_intervals(data, start, end):
    boundary = data.get('boundary', {})
    previous = {sid:(boundary['at'],mode) for sid,mode in boundary.get('previous',{}).items()}
    app, chat = [], []
    opens = []
    samples = data.get('pwa', [])
    if 'hidden' in boundary:
        samples = sorted(samples + boundary['hidden'], key=lambda r: r[0])
    for stamp, view, session in samples:
        if start <= stamp < end and view != 'hidden' and previous.get(session, (0, 'hidden'))[1] == 'hidden':
            opens.append(stamp)
        if session in previous:
            earlier, mode = previous[session]
            left, right = max(start, earlier), min(end, stamp)
            if mode != 'hidden' and left < right:
                app.append((left, right))
                if mode == 'chat':
                    chat.append((left, right))
        previous[session] = (stamp, view)
    return app, chat, opens


def daily_phone_stats(data, events, start, end, *, settings=None):
    # Detail consent clips names and counts only. Total time uses all recorded intervals.
    windows = [(start, end)]
    if settings is not None:
        consent = settings.get('app_windows', [(0, None)] if settings['apps'] else [])
        windows = [(max(a, start), min(b or end, end)) for a, b in consent if a < end and (b or end) > start]

    def visible(stamp):
        return any(a <= stamp < b for a, b in windows)

    events = list(_observations(events))
    opens = Counter(value for stamp, kind, value in events if kind == '打开' and visible(stamp))
    intervals = defaultdict(list)
    recorded = []
    pwa_app, pwa_chat, pwa_opens = _pwa_intervals(data, start, end)
    visits = chain(_visits(events), data.get('boundary', {}).get('closed', []),
                   (('VEIL', a, b) for a, b in pwa_app))
    for name, left, right in visits:
        if max(start, left) < min(end, right):
            recorded.append((max(start, left), min(end, right)))
            for a, b in windows:
                if max(a, left) < min(b, right):
                    intervals[name].append((max(a, left), min(b, right)))
    if count := sum(map(visible, pwa_opens)):
        opens['VEIL'] = max(opens['VEIL'], count)
    apps = [{'name': name, 'opens': opens[name], 'seconds': _union_seconds(intervals[name]) if name in intervals else None}
            for name in sorted(opens.keys() | intervals.keys())]
    apps.sort(key=lambda row: (-(row['seconds'] or 0), -row['opens'], row['name']))
    result = dict(veil_seconds=_union_seconds(pwa_app), chat_seconds=_union_seconds(pwa_chat), veil_opens=len(pwa_opens))
    result['pwa_observed'] = bool(pwa_app)
    if settings is not None:
        result['recorded_seconds'] = _union_seconds(recorded)
        if not windows:
            return result
    else:
        result['longest'] = next((row for row in apps if row['seconds']), None)
        result['most_opened'] = max((row for row in apps if row['opens']), key=lambda row: row['opens'], default=None)
    return dict(result, apps=apps)


PHONE_TOOL = {
    'type': 'function',
    'function': {
        'name': 'check_phone',
        'description': (
            'view=live 只在需要当前心率时临时连接已绑定手环，失败不代入旧值，自行决定是否提醒开广播。'
            '其余为 {user_name} 的手机上报记录。默认最近3条 App、电量等，stats 查使用排名。'
            'topic 查记录或7天快照（睡眠、心率步数、位置天气），day 展开一天。'
            'summary 查长期睡眠（含夜醒次数和时长）、心率、步数、使用情况和前期对比，period 或日期范围，limit 翻日值。'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'view': {'type': 'string', 'enum': ['recent', 'stats', 'summary', 'live']},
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


def _pulse_revision(data, target):
    from veil.core.facts import stable_hash

    return stable_hash((data.get('nonce'), data.get('pulse_rev'), target))


def _live_heart(directory, should_stop):
    from veil.core.facts import wrap_untrusted_tool_data

    def binding():
        if should_stop and should_stop():
            raise PairingError('已停止本次心率查询。')
        data, *_ = _read(directory, time.time())
        if metrics.paused(directory):
            raise PairingError('手机采集已暂停，本次没有实时心率。')
        if not data.get('pulse') or not data.get('pulse_rev'):
            raise PairingError('尚未绑定手环。用户可在「足迹 → 连接」授权实时心率。')
        return data['pulse'], data['pulse_rev']

    def check():
        if binding() != original:
            raise PairingError('手环授权已变化，已丢弃本次读数。')

    try:
        original = binding()
        sample = watch_pulse.read(original[0], check)
        check()
    except PairingError as exc:
        return str(exc), '被拒绝'
    except (OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else ''
        return reason or '无法读取手环设置。', '出错'
    return wrap_untrusted_tool_data(
        'phone_activity', '手环实时心率，received_at 是电脑接收时间', json.dumps(sample)
    ), '成功'


def query_history(directory, args, *, autonomy=False, should_stop=None):
    from veil.core.facts import wrap_untrusted_tool_data

    name = phone_snapshots.phone_query_summary(args)
    if not isinstance(args, dict) or not args.keys() <= PHONE_TOOL['function']['parameters']['properties'].keys():
        return '查询参数不支持。', '被拒绝', name
    view, day, app = args.get('view', 'recent'), args.get('day', ''), args.get('app', '')
    topic = args.get('topic', '')
    offset, limit = args.get('offset', 0), args.get('limit', 3)
    if view == 'live':
        if args.keys() - {'view', 'topic'} or topic not in ('', '心率', 'heart'):
            return '实时读取只支持当前心率。', '被拒绝', name
        return (*_live_heart(directory, should_stop), name)
    if view == 'summary':
        if 'day' in args or not isinstance(app, str):
            return '统计请使用 period 或 date_from 和 date_to。', '被拒绝', name
        if not (directory / ACTIVITY_FILE).is_file():
            return '手机活动感知未配对或已停用。', '被拒绝', name
        try:
            now = datetime.fromtimestamp(time.time()).astimezone()
            from veil.life import life_care
            summary = life_care.info(directory, now, args, mobile=False, autonomy=autonomy)
        except (ValueError, OverflowError) as exc:
            return str(exc), '被拒绝', name
        except OSError:
            return '生活统计读取失败。', '出错', name
        return (
            wrap_untrusted_tool_data(
                'phone_activity', '生活统计，缺测不计为零，连续晚数限查询区间', json.dumps(summary, ensure_ascii=False)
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
        data, events, midnight, yesterday, _ = _read(directory, now)
    except (OSError, ValueError):
        return '手机活动记录读取失败。', '出错', name
    if not data:
        return '手机活动感知未配对或已停用。', '被拒绝', name
    try:
        state = '采集已暂停，以下仅为历史记录。' if metrics.paused(directory) else '仅为上报记录，不代表当前状态。'
    except OSError:
        return '无法读取采集状态。', '出错', name
    if topic:
        try:
            header, body = phone_snapshots.history(directory, events, topic, day, now, offset, args.get('limit', 7))
        except (ValueError, OSError) as exc:
            return str(exc), '出错' if isinstance(exc, OSError) else '被拒绝', name
        return wrap_untrusted_tool_data('phone_activity', state + header, body), '成功', name
    day = day or 'today'
    if view == 'stats':
        start, end = (midnight, now) if day == 'today' else (yesterday, midnight)
        stats = daily_phone_stats(data, events, start, end)
        if not stats['pwa_observed']:
            stats['veil_seconds'] = stats['chat_seconds'] = None
            if not stats['veil_opens']:
                stats['veil_opens'] = None
        stats['apps'] = [row for row in stats['apps'] if not app.strip() or row['name'] == app.strip()][
            offset : offset + limit
        ]
        header = state + f'{day} · recorded completed intervals only, not system Screen Time; seconds'
        return wrap_untrusted_tool_data('phone_activity', header, json.dumps(stats, ensure_ascii=False)), '成功', name
    # Snapshot notices never displace the most recent ordinary activity.
    rows = [r for r in _timeline(events, midnight, app.strip())[day] if r['kind'] != '快照']
    if not rows and not app.strip():
        try:
            snapshots = phone_snapshots.timeline_events(directory, events, datetime.fromtimestamp(now).date())
        except OSError:
            return '生活统计读取失败。', '出错', name
        rows = _timeline(snapshots, midnight)[day]
    header = state + ('昨天' if day == 'yesterday' else '今天') + f' · 倒序共 {len(rows)} 条，间隔不等于使用时长'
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
    if data.get('wifi') and not metrics.paused(directory):
        return data['wifi']


def verify_report_key(token, key):
    if not key:
        raise PairingError('没有收到 X-Token，请检查快捷指令的头部名称。')
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', key):
        raise PairingError('X-Token 应为 43 个字符，请检查是否粘贴了完整配对码。')
    if not token or not hmac.compare_digest(key, token):
        raise PairingError('配对码与当前设备不匹配或已停用。')


def _report_rows(report, locked, now, yesterday):
    if isinstance(report, (bool, int)):
        report = _lock_state(report)
    lines = report.splitlines() if isinstance(report, str) else []
    if not lines or len(lines) > 2048:
        raise ValueError
    parsed = {}
    if any(line.strip().startswith('快照 ') for line in lines):
        sections = phone_health.snapshot_lines(lines, _NAMES | _FLAGS | {'锁屏', '电量', '位置', '记录'})
        lines = []
        for line, sleep in sections:
            if sleep:
                parsed[len(lines)] = sleep
            lines.append(line)
    if locked is not None:
        lines.append(_lock_state(locked))
    if not 1 <= len(lines) <= 128:
        raise ValueError
    return [_parse(line, now, yesterday) for line in lines], parsed


def _merge_events(events, incoming, midnight):
    # Match earlier uploads without erasing distinct events in a single batch.
    existing = Counter(events)
    for row in incoming:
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


def _excluded_event(db, settings, stamp, kind):
    if stamp < settings.get('cleared_at', 0):
        return True
    return kind in _APPS and metrics.excluded(db, settings, 'usage', str(datetime.fromtimestamp(stamp).date()))


def _settle_usage(db, settings, data, events, now):
    if 'usage' not in settings['enabled']:
        return
    days = {datetime.fromtimestamp(at).date() for at, kind, _ in events if kind in ('打开', '离开')}
    days.update(datetime.fromtimestamp(at).date() for at, _, _ in data.get('pwa', []))
    observed = datetime.fromtimestamp(now).astimezone()
    for day in sorted(days):
        start = datetime.combine(day, datetime.min.time())
        right = (start + metrics.DAY).timestamp()
        stats = daily_phone_stats(data, events, start.timestamp(), min(right, now), settings=settings)
        complete = right <= now and bool(stats['recorded_seconds'])
        receipt = metrics.upsert(db, settings, 'usage', str(day), 'footprints', observed, complete, stats, now)
        if receipt['status'] in ('added', 'updated'):
            metrics.save(db, 'sync:usage', now)


def _finish_sync(db, now, items, *, settings_changed=False):
    from veil.life.life_care import evaluate

    changed = {r['metric'] for r in items if r['status'] in ('added', 'updated')}
    accepted = changed | {r['metric'] for r in items if r['status'] == 'duplicate'}
    for metric in {r['metric'] for r in items}:
        metrics.save(db, 'attempt:' + metric, now)
        if metric in accepted:
            metrics.save(db, 'sync:' + metric, now)
            metrics.save(db, 'error:' + metric, None)
    if (settings_changed or 'sleep' in changed) and metrics.get(db, 'care'):
        evaluate(db, datetime.fromtimestamp(now).astimezone())


def _report(directory, data, events, body, report, locked, now, midnight, yesterday):
    rows = body.get('metrics') if body else None
    structured = body is not None and 'metrics' in body
    if structured and set(body) != {'metrics'}:
        raise ValueError('指标和普通活动请分批上报')
    snapshots = isinstance(report, str) and '快照 ' in report
    installed = (directory / metrics.DB_NAME).is_file()
    track = structured or snapshots and installed
    try:
        incoming, parsed = ([], {}) if structured else _report_rows(report, locked, now, yesterday)
        usage = installed and any(kind in _APPS or kind in _LOCK_STATES for _, kind, _ in incoming)
        with metrics.database(directory, write=track or usage) as db:
            settings = metrics.prefs(db)
            if settings['paused']:
                track = False
                raise ValueError('手机采集已暂停')
            receipts = []
            if structured:
                receipts = metrics.ingest(db, settings, rows, now)
            elif track:
                receipts = metrics.import_snapshots(db, settings, incoming, now, parsed=parsed)
                if not incoming and all(r['status'] == 'excluded' for r in receipts):
                    raise ValueError('该日期已删除，需先允许重新导入')
            if receipts:
                _finish_sync(db, now, receipts)
            original_count = len(incoming)
            incoming = [row for row in incoming if not _excluded_event(db, settings, row[0], row[1])]
            excluded = original_count - len(incoming)
            if incoming:
                _merge_events(events, incoming, midnight)
            if incoming or data.get('_pruned'):
                _save(directory, data, events)
            if usage:
                _settle_usage(db, settings, data, data['events'], now)
        result = {'ok': True}
        if receipts:
            result['items'] = receipts
        if excluded:
            result['excluded'] = excluded
        return result
    except ValueError:
        if track:
            batch = rows if isinstance(rows, list) else [rows]
            kinds = [r.get('metric') for r in batch if isinstance(r, dict)]
            with metrics.database(directory, write=True) as db:
                error = '上报未保存，请检查日期、来源和单位'
                for key, name in metrics.NAMES.items():
                    if key in kinds or snapshots and name in report:
                        metrics.save(db, 'error:' + key, error)
                        metrics.save(db, 'attempt:' + key, now)
        raise


def _settings(directory, data, events, body, now):
    from veil.life import life_care

    today = datetime.fromtimestamp(now).date()
    action = body['action']
    with metrics.database(directory, write=True) as db:
        settings = metrics.prefs(db)
        was_paused, enabled = settings['paused'], set(settings['enabled'])
        metrics.configure(db, settings, body, now)
        if action == 'metrics_delete':
            metric, day = body['metric'], body.get('day')
            if metric == 'sleep':
                life_care.delete_sleep(db, settings, day)
            if metric == 'usage':
                _delete_usage(data, events, day, today)
        metrics.save(db, 'prefs', settings)
        if settings['paused'] and not was_paused:
            data['pulse_rev'] = secrets.token_hex(8)
            events.append((now, '暂停采集', ''))
            sessions = {session: mode for _, mode, session in data.get('pwa', [])}
            for session, mode in sessions.items():
                if mode != 'hidden':
                    data['pwa'].append([now, 'hidden', session])
        receipts = []
        added = set(settings['enabled']) - enabled
        if action == 'metrics_delete' or added:
            receipts = metrics.import_snapshots(db, settings, events, now)
        if 'usage' in added or (action == 'metrics_restore' and body['metric'] == 'usage'):
            _settle_usage(db, settings, data, events, now)
        _finish_sync(db, now, receipts, settings_changed=True)
        if action == 'metrics_delete' or data.get('_pruned') or events != list(map(tuple, data['events'])):
            _save(directory, data, events)


def _manage(directory, body, now, events):
    from veil.life import life_care

    stamp = datetime.fromtimestamp(now).astimezone()
    today = stamp.date()
    action = body['action']
    if action == 'metrics_main':
        with metrics.database(directory, write=True) as db:
            result = metrics.confirm_sleep(db, body, today)
            life_care.evaluate(db, stamp)
            return result
    if action == 'snapshots':
        rows = sorted({
            (str(datetime.fromtimestamp(at).date()), value.partition(' ')[0])
            for at, kind, value in events if kind == '快照'
        } | {(value.split()[1], value.split()[0]) for _, _, value in metrics.recent_snapshots(directory, today)},
            reverse=True)
        rows = [dict(day=day, topic=name) for day, name in rows]
        return {'rows': rows}
    if action == 'snapshot':
        topic, day = body.get('topic'), body.get('day')
        if day in ('today', 'yesterday'):
            day = str(today - timedelta(days=day == 'yesterday'))
        if not isinstance(topic, str) or metrics.day_of(day) > today:
            raise ValueError('快照名称或日期不正确')
        return {'detail': phone_snapshots.history(directory, events, topic, day, now, 0, 20, mobile=True)[1]}
    if action == 'care':
        return life_care.manage(directory, body, stamp)
    return life_care.info(directory, stamp, body if action == 'metrics_query' else None)


def _settle_expired(directory, expired, now):
    if expired and (directory / metrics.DB_NAME).is_file():
        with metrics.database(directory, write=True) as db:
            _settle_usage(db, metrics.prefs(db), expired, expired['events'], now)


def maintain(directory):
    with _lock:
        now = time.time()
        data, events, _, _, expired = _read(directory, now)
        if not data:
            return
        if (directory / metrics.DB_NAME).is_file():
            with metrics.database(directory, write=True) as db:
                settings = metrics.prefs(db)
                metrics.prune(db, datetime.fromtimestamp(now).date())
                source = expired or data
                _settle_usage(db, settings, source, source['events'], now)
                if any(kind == '快照' for _, kind, _ in events):
                    _finish_sync(db, now, metrics.import_snapshots(db, settings, events, now))
        if data.get('_pruned') or events != list(map(tuple, data['events'])):
            _save(directory, data, events)


def _save(directory, data, events):
    data.pop('_pruned', None)
    data['events'] = sorted(events, key=lambda row: row[0])
    atomic_write_bytes(directory / ACTIVITY_FILE, json.dumps(data, ensure_ascii=False).encode())


def record_wifi_lock(directory, target, locked, *, baseline=False):
    with _lock:
        now = time.time()
        data, events, _, _, expired = _read(directory, now)
        if not target or data.get('wifi') != target or type(locked) is not bool:
            raise PairingError('无线锁屏感知已停用。')
        if metrics.paused(directory):
            return
        kind = _lock_state(locked)
        if baseline and next((row[1] for row in reversed(events) if row[1] in _LOCK_STATES), None) == kind:
            return
        _settle_expired(directory, expired, now)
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
    if action == 'pulse_scan':
        original, *_ = _read(directory, time.time())
        if not original or metrics.paused(directory):
            raise ValueError('请先配对手机并恢复采集。')
        found = watch_pulse.read()
        return dict(found, revision=_pulse_revision(original, found['target']))
    with _lock:
        path = directory / ACTIVITY_FILE
        if action == 'disable':
            with metrics.clear(directory, time.time()):
                path.unlink(missing_ok=True)
            return {'rows': []}
        now = time.time()
        try:
            data, events, midnight, yesterday, expired = _read(directory, now)
        except ValueError:
            if action in ('list', 'stats'):
                return {'damaged': True, 'rows': []}
            if action not in ('clear', 'pair'):
                raise
            data, events, midnight, expired = {}, [], now, None
        if action in METRIC_ACTIONS:
            if not data:
                raise PairingError('请先配对手机')
            if action in ('metrics_settings', 'metrics_delete', 'metrics_restore'):
                _settle_expired(directory, expired, now)
                _settings(directory, data, events, body, now)
            return _manage(directory, body, now, events)
        if action == 'stats':
            return {'paired': bool(data), 'stats': daily_phone_stats(data, events, midnight, now) if data else None}
        if action == 'pwa_view':
            if (
                not _valid_target(session)
                or view not in ('app', 'chat', 'hidden')
                or type(observed_at) not in (int, float)
                or not yesterday <= observed_at <= now + 60
            ):
                raise ValueError
            if not data:
                return {'ok': False}
            samples = data.setdefault('pwa', [])
            sample = [observed_at, view, session]
            with metrics.database(directory, write=(directory / metrics.DB_NAME).is_file()) as db:
                settings = metrics.prefs(db)
                if settings['paused'] or _excluded_event(db, settings, observed_at, '前台'):
                    return {'ok': False}
                if sample not in samples:
                    if expired:
                        _settle_usage(db, settings, expired, expired['events'], now)
                    samples.append(sample)
                    samples.sort(key=lambda row: row[0])
                    _settle_usage(db, settings, data, events, now)
                    _save(directory, data, events)
            return {'ok': True}
        if action == 'pair':
            data = {**{k: data[k] for k in ('boundary', 'pwa') if k in data}, 'nonce': secrets.token_hex(16)}
        elif action in ('pulse_on', 'pulse_off'):
            if not data:
                raise PairingError('请先配对手机。')
            if action == 'pulse_on':
                target = (body or {}).get('target')
                if (not _valid_target(target) or body.get('revision') != _pulse_revision(data, target)
                        or metrics.paused(directory)):
                    raise ValueError('配对或采集状态已变化，请重新搜索手环。')
                data['pulse'] = target
            else:
                data.pop('pulse', None)
            data['pulse_rev'] = secrets.token_hex(8)
        elif action == 'wifi_on':
            if not data or not _valid_target(target):
                raise PairingError('请先配对这台 iPhone。')
            data['wifi'] = target
        elif action == 'wifi_off':
            data.pop('wifi', None)
        elif action == 'clear':
            with metrics.clear(directory, now):
                if not data:
                    path.unlink(missing_ok=True)
                    return {'rows': []}
                events = []
                data.pop('pulse', None)
                data['pulse_rev'] = secrets.token_hex(8)
                data.pop('pwa', None)
                data.pop('boundary', None)
                _save(directory, data, events)
        elif action not in ('list', 'report'):
            raise ValueError

        token = None
        if data:
            # Derive on demand. Only the authenticated phone sees the reporting key.
            scope = f'phone-report:{directory.name}:{data["nonce"]}'.encode()
            token = base64.urlsafe_b64encode(hmac.digest(device.encode(), scope, 'sha256')).decode().rstrip('=')
        if action == 'report':
            verify_report_key(token, key)
            if body and 'sync' in body:
                if set(body) != {'sync'}:
                    raise ValueError('同步进度需单独请求')
                return metrics.sync_plan(directory, body['sync'], datetime.fromtimestamp(now).astimezone())
            _settle_expired(directory, expired, now)
            return _report(directory, data, events, body, report, locked, now, midnight, yesterday)
        if action not in ('list', 'clear'):
            _settle_expired(directory, expired, now)
        if action == 'pair' and (directory / metrics.DB_NAME).is_file():
            from veil.life.life_care import pairing_changed

            with metrics.database(directory, write=True) as db:
                pairing_changed(db)
                _save(directory, data, events)
        elif action not in ('list', 'clear') and data:
            _save(directory, data, events)
        days = _timeline(phone_snapshots.timeline_events(directory, events, datetime.fromtimestamp(now).date()), midnight)
        return {
            'key': token, 'wifi': bool(data.get('wifi')), 'pulse': bool(data.get('pulse')),
            'rows': days['today'], 'yesterday': days['yesterday'],
        }
