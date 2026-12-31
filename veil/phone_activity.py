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

from veil.life import life_care, phone_health, phone_snapshots, watch_pulse
from veil.life import life_metrics as metrics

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


def _parse(line, now, yesterday, sleep=None):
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
        if kind == '快照':
            items = list(phone_health.snapshot_measurements(label, content, now, sleep)) if label in metrics.SNAPSHOTS else []
            value = (label, items, content)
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


def _read(db, now, *, write=False, settle=False):
    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = (midnight - metrics.DAY).timestamp()
    snapshots = (midnight - 6 * metrics.DAY).timestamp()
    data = metrics.get(db, 'activity', {})
    rows = data.pop('events', [])
    events = [tuple(r) for r in rows if r[0] >= (snapshots if r[1] == '快照' else yesterday)]
    pwa = [r for r in data.get('pwa', []) if r[0] >= yesterday]
    expired = len(events) != len(rows) or len(pwa) != len(data.get('pwa', []))
    if write and (expired or settle):
        _settle_usage(db, metrics.prefs(db), data, rows, now)
    if expired:
        _retain_boundary(data, rows, yesterday, pwa)
        data['pwa'] = pwa
        if write:
            _save(db, data, events)
    return data, events, midnight.timestamp(), yesterday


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
            label, day_key = value
            day[index] = dict(title=label, time=_clock(stamp), kind='快照', day=day_key,
                              detail=f'{day_key} 的日记录 · 按接收时间显示')
            continue
        if kind in ('记录', '快照'):
            label, _, content = value if kind == '快照' else value.partition(' ')
            detail = content if kind == '记录' else '已更新，按名称和日期查询详情'
            day[index] = dict(title=label, time=_clock(stamp), kind=kind, detail=detail)
            continue
        if start is None:
            day[index] = dict(title=_battery_display(value) if kind == '电量' else value or kind,
                              time=_clock(stamp), kind=kind, detail=battery.get(index, ''))
            continue
        opened = events[start][0]
        label = '按前台切换估算' if inferred else '打开到离开间隔'
        interval = f'{label} {phone_snapshots.duration(stamp - opened)}'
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
    return max(1, round(total)) if total else 0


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


def _usage(data, events):
    """Resolve visits once before slicing by local day and consent."""
    boundary = data.get('boundary', {})
    previous = {sid: (boundary['at'], mode) for sid, mode in boundary.get('previous', {}).items()}
    app, chat, opens = [], [], []
    samples = data.get('pwa', [])
    if 'hidden' in boundary:
        samples = sorted(samples + boundary['hidden'], key=lambda r: r[0])
    for stamp, view, session in samples:
        earlier, mode = previous.get(session, (stamp, 'hidden'))
        if view != 'hidden' and mode == 'hidden':
            opens.append(stamp)
        if mode != 'hidden' and earlier < stamp:
            app.append((earlier, stamp))
            if mode == 'chat':
                chat.append((earlier, stamp))
        previous[session] = stamp, view
    events = list(_observations(events))
    locks = [t for t, k, v in events if k == '锁屏采样' and v == '手机已锁定']
    visits = list(_visits(events))
    visits.extend((n, a, b) for n, a, b in boundary.get('closed', []) if not any(a <= t < b for t in locks))
    visits.extend(('VEIL', a, b) for a, b in app)
    return visits, [(t, v) for t, k, v in events if k == '打开'], app, chat, opens


def daily_phone_stats(usage, start, end, *, settings=None):
    visits, launches, pwa_app, pwa_chat, pwa_opens = usage
    windows = [(start, end, True)]
    if settings is not None:
        windows = [(max(a, start), min(b if b is not None else end, end), detail)
                   for a, b, detail in settings.get('usage_windows', []) if a < end and (b is None or b > start)]
        day = str(datetime.fromtimestamp(start).date())
        if restored := settings.get('restored', {}).get('usage', {}).get(day):
            windows.append((start, min(end, restored), False))
        if not windows:
            return None

    def visible(stamp):
        return any(detail and a <= stamp < b for a, b, detail in windows)

    def clipped(left, right):
        for a, b, detail in windows:
            if max(a, left) < min(b, right):
                yield max(a, left), min(b, right), detail

    opens = Counter(value for stamp, value in launches if visible(stamp))
    intervals = defaultdict(list)
    recorded = []
    for name, left, right in visits:
        for a, b, detail in clipped(left, right):
            recorded.append((a, b))
            if detail:
                intervals[name].append((a, b))
    if count := sum(map(visible, pwa_opens)):
        opens['VEIL'] = max(opens['VEIL'], count)
    apps = [{'name': name, 'opens': opens[name], 'seconds': _union_seconds(intervals[name]) if name in intervals else None}
            for name in sorted(opens.keys() | intervals.keys())]
    apps.sort(key=lambda row: (-(row['seconds'] or 0), -row['opens'], row['name']))

    def duration(ranges):
        return _union_seconds((a, b) for left, right in ranges for a, b, _ in clipped(left, right))

    veil = duration(pwa_app)
    pwa_count = sum(any(a <= at < b for a, b, _ in windows) for at in pwa_opens)
    result = dict(veil_seconds=veil or None, chat_seconds=duration(pwa_chat) if veil else None,
                  veil_opens=pwa_count if veil or pwa_count else None)
    if settings is not None:
        result['recorded_seconds'] = _union_seconds(recorded)
        if not any(detail for _, _, detail in windows):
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
        with metrics.database(directory) as db:
            data = metrics.binding(db)
            if metrics.prefs(db)['paused']:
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
    if not all(isinstance(v, str) for v in (topic, app, day)) or view not in ('summary', 'stats', 'recent'):
        return '查询参数不支持。', '被拒绝', name
    topic, app = topic.strip(), app.strip()
    now = time.time()
    stamp = datetime.fromtimestamp(now).astimezone()
    review = autonomy and view == 'summary' and topic in ('sleep', '睡眠')
    try:
        with metrics.database(directory, write=review) as db:
            if not metrics.binding(db):
                return '手机活动感知未配对或已停用。', '被拒绝', name
            settings = metrics.prefs(db)
            if view == 'summary':
                if 'day' in args:
                    raise ValueError('统计请使用 period 或 date_from 和 date_to。')
                summary = metrics.report(db, settings, args, stamp.date(), mobile=False)
                if review:
                    if ref := life_care.review_ref(db, stamp, summary['current']):
                        summary['care_ref'] = ref
                header = '生活统计，缺测不计为零，连续晚数限查询区间'
                return wrap_untrusted_tool_data('phone_activity', header, json.dumps(summary, ensure_ascii=False)), '成功', name
            if args.keys() & {'date_from', 'date_to', 'period', 'compare'} or topic and (app or view == 'stats'):
                raise ValueError('请选择活动、统计或快照。')
            if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 20:
                raise ValueError('请选择非负偏移量和 1–20 条记录。')
            if day not in ('', 'today', 'yesterday'):
                if not topic:
                    raise ValueError('请选择今天、昨天，或指定快照名称及日期。')
                if day != 'recent':
                    metrics.day_of(day)
            data, events, midnight, yesterday = _read(db, now)
        state = '采集已暂停，以下仅为历史记录。' if settings['paused'] else '仅为上报记录，不代表当前状态。'
        if topic:
            header, body = phone_snapshots.history(directory, events, topic, day, now, offset, args.get('limit', 7))
        elif view == 'stats':
            start, end = (yesterday, midnight) if day == 'yesterday' else (midnight, now)
            stats = daily_phone_stats(_usage(data, events), start, end)
            stats['apps'] = [r for r in stats['apps'] if not app or r['name'] == app][offset : offset + limit]
            header = f'{day or "today"} · recorded completed intervals only, not system Screen Time; seconds'
            body = json.dumps(stats, ensure_ascii=False)
        else:
            header, body = _recent(directory, events, midnight, day or 'today', app, offset, limit)
        return wrap_untrusted_tool_data('phone_activity', state + header, body), '成功', name
    except (ValueError, OverflowError) as exc:
        return str(exc), '被拒绝', name
    except OSError:
        return '手机活动记录读取失败。', '出错', name


def _recent(directory, events, midnight, day, app, offset, limit):
    # Snapshot notices never displace the most recent ordinary activity.
    rows = [r for r in _timeline(events, midnight, app)[day] if r['kind'] != '快照']
    if not rows and not app:
        snapshots = phone_snapshots.timeline_events(directory, events, datetime.fromtimestamp(midnight).date())
        rows = _timeline(snapshots, midnight)[day]
    header = ('昨天' if day == 'yesterday' else '今天') + f' · 倒序共 {len(rows)} 条，间隔不等于使用时长'
    if offset + limit < len(rows):
        header += f' · 下一页 offset={offset + limit}'
    lines = []
    for row in rows[offset : offset + limit]:
        label = row['title']
        if label != row['kind'] and row['kind'] != '打开 → 离开':
            label = f'{row["kind"]} {label}'
        lines.append(f'{row["time"]} {label}' + (f'（{row["detail"]}）' if row['detail'] else ''))
    return header, '\n'.join(lines) or '没有符合条件的上报记录。'


def activity_revision(directory):
    try:
        path = directory / metrics.DB_NAME
        return f'{path.stat().st_mtime_ns}-{datetime.now().date()}'
    except FileNotFoundError:
        return ''
    except OSError:
        return None


def wifi_target(directory):
    try:
        with metrics.database(directory) as db:
            if not metrics.prefs(db)['paused']:
                return metrics.binding(db).get('wifi')
    except (OSError, ValueError):
        return None


def report_key(directory, device):
    with metrics.database(directory) as db:
        phone = metrics.binding(db)
        if phone:
            scope = f'phone-report:{directory.name}:{phone["nonce"]}'.encode()
            return base64.urlsafe_b64encode(hmac.digest(device.encode(), scope, 'sha256')).decode().rstrip('=')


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
    if any(line.strip().startswith('快照 ') for line in lines):
        sections = phone_health.snapshot_lines(lines, _NAMES | _FLAGS | {'锁屏', '电量', '位置', '记录'})
        rows = [_parse(line, now, yesterday, sleep) for line, sleep in sections]
    else:
        rows = [_parse(line, now, yesterday) for line in lines]
    if locked is not None:
        rows.append((now, _lock_state(locked), ''))
    if not 1 <= len(rows) <= 128:
        raise ValueError
    return rows


def _merge_events(events, incoming, midnight):
    # Match earlier uploads without erasing distinct events in a single batch.
    existing = Counter(row for row in events if row[1] != '快照')
    latest = {}
    for row in incoming:
        if row[1] == '快照':
            latest[row[2][0]] = row
        elif existing[row]:
            existing[row] -= 1
        else:
            events.append(row)
    if latest:
        events[:] = [r for r in events if r[0] < midnight or r[1] != '快照' or r[2][0] not in latest]
        events.extend(latest.values())


def _excluded_event(db, settings, stamp, kind):
    if stamp < settings.get('cleared_at', 0):
        return True
    return kind in _APPS and metrics.excluded(db, settings, 'usage', str(datetime.fromtimestamp(stamp).date()))


def _settle_usage(db, settings, data, events, now):
    if not settings.get('usage_windows') and not settings.get('restored', {}).get('usage'):
        return
    days = {datetime.fromtimestamp(at).date() for at, kind, _ in events if kind in ('打开', '离开')}
    days.update(datetime.fromtimestamp(at).date() for at, _, _ in data.get('pwa', []))
    observed = datetime.fromtimestamp(now).astimezone()
    usage = _usage(data, events)
    for day in sorted(days):
        start = datetime.combine(day, datetime.min.time())
        right = (start + metrics.DAY).timestamp()
        stats = daily_phone_stats(usage, start.timestamp(), min(right, now), settings=settings)
        if stats is None:
            continue
        if not (stats['recorded_seconds'] or stats['veil_opens'] or stats.get('apps')):
            db.execute("DELETE FROM daily WHERE metric='usage' AND day=?", (str(day),))
            continue
        complete = right <= now and bool(stats['recorded_seconds'])
        receipt = metrics.upsert(db, settings, 'usage', str(day), 'footprints', observed, complete, stats, now)
        if receipt['status'] in ('added', 'updated'):
            metrics.save(db, 'sync:usage', now)


def _finish_sync(db, now, items):
    changed = {r['metric'] for r in items if r['status'] in ('added', 'updated')}
    accepted = changed | {r['metric'] for r in items if r['status'] == 'duplicate'}
    for metric in {r['metric'] for r in items}:
        metrics.save(db, 'attempt:' + metric, now)
        if metric in accepted:
            metrics.save(db, 'sync:' + metric, now)
            metrics.save(db, 'error:' + metric, None)
    if 'sleep' in changed and metrics.get(db, 'care'):
        life_care.evaluate(db, datetime.fromtimestamp(now).astimezone())


def _report(directory, body, now):
    report, rows = body.get('event'), body.get('metrics')
    structured = 'metrics' in body
    if structured and set(body) != {'metrics'}:
        raise ValueError('指标和普通活动请分批上报')
    snapshots = isinstance(report, str) and '快照 ' in report
    track = structured or snapshots
    try:
        with metrics.database(directory, write=True) as db:
            settings = metrics.prefs(db)
            if settings['paused']:
                track = False
                raise ValueError('手机采集已暂停')
            if structured:
                receipts = metrics.ingest(db, settings, rows, now)
                _finish_sync(db, now, receipts)
                return {'ok': True, 'items': receipts}
            data, events, midnight, yesterday = _read(db, now, write=True)
            incoming = _report_rows(report, body.get('locked'), now, yesterday)
            receipts = []
            if snapshots:
                receipts = metrics.import_snapshots(db, settings, incoming, now)
                if not incoming and all(r['status'] == 'excluded' for r in receipts):
                    raise ValueError('该日期已删除，需先允许重新导入')
            if receipts:
                _finish_sync(db, now, receipts)
            original_count = len(incoming)
            incoming = [row for row in incoming if not _excluded_event(db, settings, row[0], row[1])]
            excluded = original_count - len(incoming)
            if incoming:
                _merge_events(events, incoming, midnight)
                changed = any(kind in _APPS or kind in _LOCK_STATES for _, kind, _ in incoming)
                _save(db, data, events, settle_at=now if changed else None)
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


def _settings(db, settings, body, now):
    action, metric = body['action'], body.get('metric')
    was_paused, enabled = settings['paused'], set(settings['enabled'])
    deleting = action == 'metrics_delete'
    restore = action == 'metrics_restore' and metric == 'usage'
    # Settle expiring visits under the old consent before replacing or deleting anything.
    touches_activity = deleting or restore or 'enabled' in body or body.get('paused')
    if touches_activity:
        data, events, *_ = _read(db, now, write=True)
    metrics.configure(db, settings, body, now)
    added = set(settings['enabled']) - enabled
    pause = settings['paused'] and not was_paused
    if deleting and metric == 'sleep':
        life_care.delete_sleep(db, settings, body.get('day'))
    metrics.save(db, 'prefs', settings)
    if touches_activity and (pause or deleting or added or restore):
        if deleting and metric == 'usage':
            _delete_usage(data, events, body.get('day'), datetime.fromtimestamp(now).date())
        if pause:
            metrics.save(db, 'phone', dict(metrics.binding(db), pulse_rev=secrets.token_hex(8)))
            events.append((now, '暂停采集', ''))
            sessions = {session: mode for _, mode, session in data.get('pwa', [])}
            data.setdefault('pwa', []).extend([now, 'hidden', sid] for sid, mode in sessions.items() if mode != 'hidden')
        receipts = metrics.import_snapshots(db, settings, events, now) if deleting or added else []
        _save(db, data, events, settle_at=now if 'usage' in added or restore else None)
        _finish_sync(db, now, receipts)


def _manage(directory, body, now):
    stamp = datetime.fromtimestamp(now).astimezone()
    today, action = stamp.date(), body['action']
    if action == 'care':
        return life_care.manage(directory, body, stamp)
    writing = action in ('metrics_main', 'metrics_settings', 'metrics_delete', 'metrics_restore')
    care = (action == 'metrics_info' and not body.get('settings_only')) or (action == 'metrics_settings' and 'care' in body)
    with metrics.database(directory, write=writing or care) as db:
        if not metrics.binding(db):
            raise PairingError('请先配对手机')
        settings = metrics.prefs(db)
        if action == 'metrics_main':
            result = metrics.confirm_sleep(db, body, today)
            life_care.evaluate(db, stamp)
            return result
        if writing:
            _settings(db, settings, body, now)
            if body.get('metric') == 'sleep':
                life_care.evaluate(db, stamp)
        if action == 'metrics_query':
            return dict(metrics.report(db, settings, body, today, mobile=True), settings=settings)
        if care:
            return dict(rule=life_care.status(db, settings, metrics.get(db, 'care') or {}, stamp), settings=settings)
        if action not in ('snapshot', 'snapshots'):
            return dict(settings=settings)
        _, events, *_ = _read(db, now)
    if action == 'snapshots':
        rows = {(str(datetime.fromtimestamp(at).date()), v[0]) for at, kind, v in events if kind == '快照'}
        rows.update((day, name) for _, name, day in metrics.recent_snapshots(directory, today))
        return {'rows': [dict(day=d, topic=name) for d, name in sorted(rows, reverse=True)]}
    topic, day = body.get('topic'), body.get('day')
    if day in ('today', 'yesterday'):
        day = str(today - timedelta(days=day == 'yesterday'))
    if not isinstance(topic, str) or metrics.day_of(day) > today:
        raise ValueError('快照名称或日期不正确')
    return {'detail': phone_snapshots.history(directory, events, topic, day, now, 0, 20, mobile=True)[1]}


def maintain(directory):
    with _lock:
        if not metrics.paired(directory):
            return
        now = time.time()
        with metrics.database(directory, write=True) as db:
            _read(db, now, write=True, settle=True)
            metrics.prune(db, datetime.fromtimestamp(now).date())


def _save(db, data, events, *, settle_at=None):
    events.sort(key=lambda row: row[0])
    metrics.save(db, 'activity', dict(data, events=events))
    if settle_at is not None:
        _settle_usage(db, metrics.prefs(db), data, events, settle_at)


def record_wifi_lock(directory, target, locked, *, baseline=False):
    with _lock, metrics.database(directory, write=True) as db:
        if not target or metrics.binding(db).get('wifi') != target or type(locked) is not bool:
            raise PairingError('无线锁屏感知已停用。')
        settings = metrics.prefs(db)
        if settings['paused']:
            return
        now = time.time()
        data, events, *_ = _read(db, now, write=True)
        kind = _lock_state(locked)
        if baseline and next((row[1] for row in reversed(events) if row[1] in _LOCK_STATES), None) == kind:
            return
        events.append((now, kind, 'baseline' if baseline else 'change'))
        _save(db, data, events, settle_at=now)


def activity(directory, action, *, device, key='', target=None, body=None):
    body = body or {}
    if action == 'pulse_scan':
        with metrics.database(directory) as db:
            original = metrics.binding(db)
            if not original or metrics.prefs(db)['paused']:
                raise ValueError('请先配对手机并恢复采集。')
        found = watch_pulse.read()
        return dict(found, revision=_pulse_revision(original, found['target']))
    with _lock:
        now = time.time()
        if action == 'report':
            verify_report_key(report_key(directory, device), key)
            if 'sync' in body:
                if set(body) != {'sync'}:
                    raise ValueError('同步进度需单独请求')
                return metrics.sync_plan(directory, body['sync'], datetime.fromtimestamp(now).astimezone())
            return _report(directory, body, now)
        if action in METRIC_ACTIONS:
            return _manage(directory, body, now)
        with metrics.database(directory, write=action not in ('list', 'stats')) as db:
            try:
                phone = metrics.binding(db)
            except ValueError:
                if action in ('list', 'stats'):
                    return {'damaged': True, 'rows': []}
                if action not in ('clear', 'disable', 'pair'):
                    raise
                phone = {}
            if action in ('clear', 'disable'):
                metrics.clear(db, now)
                phone = {k: phone[k] for k in ('nonce', 'wifi') if k in phone} if action == 'clear' else {}
                _save(db, {}, [])
            elif action == 'pair':
                phone = dict(nonce=secrets.token_hex(16))
                if rule := metrics.get(db, 'care'):
                    for item in rule.get('due_items', []):
                        item['ref'] = None
                    metrics.save(db, 'care', rule)
            elif action in ('pulse_on', 'pulse_off', 'wifi_on', 'wifi_off'):
                if not phone:
                    raise PairingError('请先配对手机。')
                name, switch = action.split('_')
                if name == 'pulse':
                    target = body.get('target')
                    if switch == 'on' and (body.get('revision') != _pulse_revision(phone, target)
                                           or metrics.prefs(db)['paused']):
                        raise ValueError('配对或采集状态已变化，请重新搜索手环。')
                    phone['pulse_rev'] = secrets.token_hex(8)
                if switch == 'on':
                    if not _valid_target(target):
                        raise PairingError('请先配对设备。')
                    phone[name] = target
                else:
                    phone.pop(name, None)
            elif action == 'pwa_view':
                data, events, _, yesterday = _read(db, now, write=True)
                session, view, observed_at = body.get('session'), body.get('view'), body.get('at')
                if (not _valid_target(session) or view not in ('app', 'chat', 'hidden')
                        or type(observed_at) not in (int, float) or not yesterday <= observed_at <= now + 60):
                    raise ValueError
                settings = metrics.prefs(db)
                if not phone or settings['paused'] or _excluded_event(db, settings, observed_at, '前台'):
                    return {'ok': False}
                samples = data.setdefault('pwa', [])
                sample = [observed_at, view, session]
                if sample not in samples:
                    samples.append(sample)
                    samples.sort(key=lambda row: row[0])
                    _save(db, data, events, settle_at=now)
                return {'ok': True}
            elif action not in ('list', 'stats'):
                raise ValueError
            if action not in ('list', 'stats'):
                metrics.save(db, 'phone', phone or None)
            timeline = action == 'list' and not body.get('settings_only')
            if timeline or action == 'stats':
                data, events, midnight, _ = _read(db, now)
            if action == 'stats':
                stats = daily_phone_stats(_usage(data, events), midnight, now) if phone else None
                return {'paired': bool(phone), 'stats': stats}
        result = dict(key=report_key(directory, device), wifi=bool(phone.get('wifi')), pulse=bool(phone.get('pulse')))
        if timeline:
            snapshots = phone_snapshots.timeline_events(directory, events, datetime.fromtimestamp(now).date())
            days = _timeline(snapshots, midnight)
            result.update(rows=days['today'], yesterday=days['yesterday'])
        elif action in ('clear', 'disable'):
            result.update(rows=[], yesterday=[])
        return result
