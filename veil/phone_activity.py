"""Role-local iPhone reports. Only the paired gateway can issue reporting keys."""
import base64
import hmac
import json
import re
import secrets
import threading
import time
from collections import Counter
from datetime import datetime, timedelta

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
    if '|' in line:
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
    try:
        data = json.loads((directory / ACTIVITY_FILE).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}, [], midnight.timestamp(), yesterday
    if (not isinstance(data, dict) or not isinstance(data.get('events'), list)
            or not isinstance(data.get('nonce'), str) or not re.fullmatch('[0-9a-f]{32}', data['nonce'])
            or 'wifi' in data and not _valid_target(data['wifi'])):
        raise ValueError
    rows = []
    for row in data['events']:
        if not (isinstance(row, list) and len(row) == 3 and type(row[0]) in (int, float)
                and isinstance(row[1], str) and isinstance(row[2], str)):
            raise ValueError
        if yesterday <= row[0] <= now + 60:
            rows.append(tuple(row))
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


def _app_battery(events):
    # The App and its battery sample are adjacent lines of one timed report.
    return {i: '电量 ' + events[i + 1][2] for i, (stamp, kind, _) in enumerate(events[:-1])
            if kind == '打开' and events[i + 1][:2] == (stamp, '电量')}


def _timeline(events, midnight, app=None):
    """Fold each interval once, then project both local days from the same matched events."""
    events = list(_observations(events))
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
        if start is None:
            day[index] = dict(title=value or kind, time=_clock(stamp), kind=kind, detail=battery.get(index, ''))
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


PHONE_TOOL = {'type': 'function', 'function': {
    'name': 'footprints',
    'description': '{user_name}’s Footprints。今天最新6条，昨天传 yesterday。',
    'parameters': {'type': 'object', 'properties': {
        'day': {'type': 'string'},
        'app': {'type': 'string'},
        'offset': {'type': 'integer'},
        'limit': {'type': 'integer'},
    }},
}}


def query_history(directory, args):
    from veil.core.facts import wrap_untrusted_tool_data
    name = 'footprints'
    if not isinstance(args, dict) or not args.keys() <= PHONE_TOOL['function']['parameters']['properties'].keys():
        return '只支持 day、app、offset、limit。', '被拒绝', name
    day, app = args.get('day', 'today'), args.get('app', '')
    offset, limit = args.get('offset', 0), args.get('limit', 6)
    if (day not in ('today', 'yesterday') or not isinstance(app, str) or type(offset) is not int
            or offset < 0 or type(limit) is not int or not 1 <= limit <= 20):
        return '请选择今天或昨天、应用名、非负偏移量和 1–20 条记录。', '被拒绝', name
    try:
        data, events, midnight, _ = _read(directory, time.time())
    except (OSError, ValueError):
        return '手机活动记录读取失败。', '出错', name
    if not data:
        return '手机活动感知未配对或已停用。', '被拒绝', name
    rows = _timeline(events, midnight, app.strip())[day]
    header = ('昨天' if day == 'yesterday' else '今天') + f' · 倒序共 {len(rows)} 条，间隔不等于使用时长'
    if offset + limit < len(rows):
        header += f' · 下一页 offset={offset + limit}'
    lines = []
    for row in rows[offset:offset + limit]:
        label = row['title']
        if label != row['kind'] and row['kind'] != '打开 → 离开':
            label = f"{row['kind']} {label}"
        lines.append(f"{row['time']} {label}" + (f"（{row['detail']}）" if row['detail'] else ''))
    return wrap_untrusted_tool_data('phone_activity', header, '\n'.join(lines) or '没有符合条件的上报记录。'), '成功', name


def phone_events(directory, after=0):
    """Keep each observation for interaction notices, even when the day view joins a session."""
    try:
        _, events, midnight, _ = _read(directory, time.time())
    except (OSError, ValueError):
        return []
    events = list(_observations(events))
    latest_app = next((e for e in reversed(events) if e[1] in _APPS), None)
    _, exits = _sessions(events)
    battery = _app_battery(events)
    notices = []
    for index, (stamp, kind, value) in enumerate(events):
        if stamp <= after or index - 1 in battery:
            continue
        if stamp < midnight:
            if kind != '打开' or (stamp, kind, value) != latest_app:
                continue
            value += '（昨日打开，未收到离开记录）'
        if index in exits:
            start = exits[index]
            detail = _interval(events, start, stamp, value == '前台')
            value = f'{events[start][2]}（{detail}）'
        if index in battery:
            value += ' · ' + battery[index]
        notices.append({'time': datetime.fromtimestamp(stamp).astimezone().isoformat(),
                        'text': f'{kind} {value}'.strip()})
    return notices


def wifi_target(directory):
    try:
        data, *_ = _read(directory, time.time())
    except (OSError, ValueError):
        return None
    return data.get('wifi')


def _merge_report(events, token, key, report, locked, now, yesterday):
    if not key:
        raise PairingError('没有收到 X-Token，请检查快捷指令的头部名称。')
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', key):
        raise PairingError('X-Token 应为 43 个字符，请检查是否粘贴了完整配对码。')
    if not token or not hmac.compare_digest(key, token):
        raise PairingError('配对码与当前设备不匹配或已停用。')
    if isinstance(report, (bool, int)):
        report = _lock_state(report)
    lines = report.splitlines() if isinstance(report, str) else []
    if locked is not None and lines:
        lines.append(_lock_state(locked))
    if not 1 <= len(lines) <= 128:
        raise ValueError
    # Match earlier uploads without erasing distinct events in a single batch.
    existing = Counter(events)
    for line in lines:
        row = _parse(line, now, yesterday)
        if existing[row]:
            existing[row] -= 1
        else:
            events.append(row)


def _save(directory, data, events):
    data['events'] = sorted(events, key=lambda row: row[0])
    atomic_write_bytes(directory / ACTIVITY_FILE, json.dumps(data, ensure_ascii=False).encode())


def record_wifi_lock(directory, target, locked, *, baseline=False):
    with _lock:
        now = time.time()
        data, events, *_ = _read(directory, now)
        if not target or data.get('wifi') != target or type(locked) is not bool:
            raise PairingError('无线锁屏感知已停用。')
        kind = _lock_state(locked)
        if baseline and next((row[1] for row in reversed(events) if row[1] in _LOCK_STATES), None) == kind:
            return
        events.append((now, kind, 'baseline' if baseline else 'change'))
        _save(directory, data, events)


def activity(directory, action, *, device, key='', report='', locked=None, target=None):
    with _lock:
        path = directory / ACTIVITY_FILE
        if action == 'disable':
            path.unlink(missing_ok=True)
            return {'rows': []}
        now = time.time()
        try:
            data, events, midnight, yesterday = _read(directory, now)
        except ValueError:
            if action == 'list':
                return {'damaged': True, 'rows': []}
            if action not in ('clear', 'pair'):
                raise
            data, events, midnight = {}, [], now
        if action == 'pair':
            data = {'nonce': secrets.token_hex(16)}
        elif action == 'wifi_on':
            if not data or not _valid_target(target):
                raise PairingError('请先配对这台 iPhone。')
            data['wifi'] = target
        elif action == 'wifi_off':
            data.pop('wifi', None)
        elif action == 'clear':
            if not data:
                path.unlink(missing_ok=True)
            events = []
        elif action not in ('list', 'report'):
            raise ValueError

        token = None
        if data:
            # Derive on demand. Only the authenticated phone sees the reporting key.
            scope = f"phone-report:{directory.name}:{data['nonce']}".encode()
            token = base64.urlsafe_b64encode(hmac.digest(device.encode(), scope, 'sha256')).decode().rstrip('=')
        if action == 'report':
            _merge_report(events, token, key, report, locked, now, yesterday)
            _save(directory, data, events)
            return {'ok': True}
        if action != 'list' and data:
            _save(directory, data, events)
        days = _timeline(events, midnight)
        return {'key': token, 'wifi': bool(data.get('wifi')), 'rows': days['today'], 'yesterday': days['yesterday']}
