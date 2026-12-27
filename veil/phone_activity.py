"""Shortcuts reports are observations for one character, never chat commands."""
from datetime import datetime
import hashlib
import hmac
import json
import re
import secrets
import threading
import time

from veil.paths import atomic_write_bytes

_lock = threading.Lock()
_NAMES = {'打开', '离开', '前台', '专注开启', '专注关闭', '连上WiFi', '断开WiFi', '蓝牙连接', '蓝牙断开', '到达', '离开地点'}
_FLAGS = {'开始充电', '停止充电', '已锁定', '未锁定', '低电量开启', '低电量关闭'}


def _parse(line, now):
    stamp = now
    if '|' in line:
        date, line = line.split('|', 1)
        moment = datetime.fromisoformat(date.strip())
        if moment.tzinfo is None:
            raise ValueError
        stamp = int(moment.timestamp())
        if not now - 86400 <= stamp <= now + 60:
            raise ValueError
    kind, _, value = line.strip().partition(' ')
    value = value.strip()
    if kind in _NAMES:
        if not value or len(value) > 48 or not value.isprintable() or '|' in value:
            raise ValueError
    elif kind == '电量':
        value = value.rstrip('%')
        if not re.fullmatch(r'[0-9]{1,3}', value) or int(value) > 100:
            raise ValueError
        value += '%'
    elif kind == '位置':
        if not re.fullmatch(r'-?[0-9]{1,3}(?:[.][0-9]+)?[,， ] *-?[0-9]{1,3}(?:[.][0-9]+)?', value):
            raise ValueError
        lat, lon = map(float, re.split('[,， ]+', value))
        if abs(lat) > 90 or abs(lon) > 180:
            raise ValueError
        value = f'{lat:.6f}, {lon:.6f}'
    elif kind not in _FLAGS or value:
        raise ValueError
    return [stamp, kind, value]


def _read(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'digest': '', 'events': []}
    if not isinstance(data, dict) or not isinstance(data.get('digest'), str) or not isinstance(data.get('events'), list):
        raise ValueError
    return data


def _recent(data, now):
    return [row for row in data['events'] if isinstance(row, list) and len(row) == 3
            and type(row[0]) is int and now - 86400 <= row[0] <= now + 60
            and isinstance(row[1], str) and isinstance(row[2], str)]


def _display(events, *, summary=False):
    active = None
    rows = []
    for stamp, kind, value in events:
        text = (kind + ' ' + value).strip()
        if kind == '打开':
            active = (stamp, value, len(rows))
        elif kind == '离开' and active and active[1] == value:
            text += f'（打开到离开间隔 {stamp - active[0]} 秒）'
            active = None
        elif kind == '前台' and active and active[1] != value:
            active = None
        rows.append(datetime.fromtimestamp(stamp).strftime('%m-%d %H:%M:%S ') + text)
    if active:
        rows[active[2]] += '（未收到离开记录）'
    if summary:
        recent = rows[-3:]
        if active and active[2] < len(rows) - 3:
            recent.insert(0, rows[active[2]])
        return recent
    return rows


PHONE_TOOL = {'type': 'function', 'function': {
    'name': 'phone_history',
    'description': 'Read reported phone activity from the last 24 hours, latest first. Optional exact app name. Missing exit events do not imply continued use. No live device access.',
    'parameters': {'type': 'object', 'additionalProperties': False, 'properties': {
        'app': {'type': 'string', 'description': 'App name as reported, e.g. 小红书'},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 128, 'default': 20},
    }},
}}


def query_history(directory, args):
    from veil.core.facts import wrap_untrusted_tool_data
    name = 'phone_history'
    if not isinstance(args, dict) or args.keys() - {'app', 'limit'}:
        return '只支持 app 和 limit。', '被拒绝', name
    app, limit = args.get('app'), args.get('limit', 20)
    if type(limit) is not int or not 1 <= limit <= 128 or ('app' in args and not (isinstance(app, str) and app.strip())):
        return 'app 应为应用名，limit 为 1 到 128 的整数。', '被拒绝', name
    try:
        data = _read(directory / 'phone-activity.json')
    except (OSError, ValueError):
        return '手机活动记录读取失败。', '出错', name
    if not data['digest']:
        return '手机活动感知未配对或已停用。', '被拒绝', name
    events = _recent(data, int(time.time()))
    rows = [line for (_, kind, value), line in zip(events, _display(events))
            if not app or (kind in ('打开', '离开', '前台') and value == app.strip())]
    result = '\n'.join(reversed(rows[-limit:])) or '没有符合条件的上报记录。'
    return wrap_untrusted_tool_data('phone_activity', f'最近 24 小时共匹配 {len(rows)} 条，按本地时间倒序，仅为历史采样。', result), '成功', name


def phone_context(directory):
    try:
        events = _recent(_read(directory / 'phone-activity.json'), int(time.time()))
    except (OSError, ValueError):
        return ''
    if not events:
        return ''
    return '手机动态（历史采样，未收到离开记录不代表仍在使用，详情可查 phone_history）：\n' + '\n'.join(_display(events, summary=True))


class PairingError(Exception):
    pass


def activity(directory, action, *, key='', report=''):
    path = directory / 'phone-activity.json'
    with _lock:
        now = int(time.time())
        data = _read(path)
        events = _recent(data, now)
        result = {}
        if action == 'report':
            if not key:
                raise PairingError('没有收到 X-Token，请检查快捷指令的头部名称。')
            if not re.fullmatch(r'[A-Za-z0-9_-]{43}', key):
                raise PairingError('X-Token 应为 43 个字符，请检查是否粘贴了完整配对码。')
            if not data['digest'] or not hmac.compare_digest(data['digest'], hashlib.sha256(key.encode()).hexdigest()):
                raise PairingError('配对码与当前设备不匹配或已停用。')
            lines = report.splitlines() if isinstance(report, str) else []
            if not 1 <= len(lines) <= 128:
                raise ValueError
            for line in lines:
                row = _parse(line, now)
                if row not in events:
                    events.append(row)
            events.sort(key=lambda row: row[0])
            events = events[-128:]
        elif action == 'pair':
            result['key'] = secrets.token_urlsafe(32)
            data['digest'] = hashlib.sha256(result['key'].encode()).hexdigest()
        elif action == 'clear':
            events = []
        elif action == 'disable':
            path.unlink(missing_ok=True)
            return {'enabled': False, 'rows': []}
        elif action != 'list':
            raise ValueError
        if action != 'list':
            data['events'] = events
            atomic_write_bytes(path, json.dumps(data, ensure_ascii=False).encode())
        if action == 'report':
            return {'ok': True}
        return {**result, 'enabled': bool(data['digest']), 'rows': _display(events)[::-1]}
