"""Opt-in lock-screen reminders for messages and requests."""
from functools import wraps
from http.client import HTTPSConnection, HTTPException
import json
import logging
import re
from threading import Thread
from urllib.parse import urlsplit

from dotenv import dotenv_values

from veil.core.agent_types import UserError, now
from veil.core.runtime_env import env_file


FAILURE_LOG = 'phone-push-errors.jsonl'
KINDS = {'chat': ('聊天消息', '给你发了一条新消息'), 'danmaku': ('弹幕', '给你发了一条弹幕'),
         'approval': ('授权申请', '有个申请待你确认')}
FAILURES = {'http_error': 'Bark 返回 HTTP {}，未确认送达。',
            'rejected': 'Bark 拒收，返回代码 {}。',
            'unconfirmed': '连接中断或返回无效，无法确认 Bark 是否收到。',
            'setup': '未发出：Bark 配置缺失有效地址，或读取配置、启动推送失败。'}


def _record_failure(store, character_id, kind, reason, status=None):
    logging.warning('Bark notification %s (%s)', reason, status)
    if store is not None and character_id:
        try:
            store.append(f'{character_id}/{FAILURE_LOG}', {
                'time': now(), 'kind': kind, 'reason': reason, 'status': status,
            })
        except (OSError, UserError):
            logging.warning('Could not record Bark notification failure')


def failure_issues(rows, cutoff, parse_time, issue):
    for row in rows:
        when = parse_time(row.get('time'))
        reason, kind, status = row.get('reason'), row.get('kind'), row.get('status')
        if when is None or when < cutoff or not isinstance(reason, str) or reason not in FAILURES:
            continue
        label = KINDS.get(kind, ('通知', ''))[0] if isinstance(kind, str) else '通知'
        yield issue(when, 'notification', 'bark_push_failed', 'error', f'Bark {label}推送异常',
                    detail=FAILURES[reason].format(status if type(status) is int else '未知'),
                    extra={'module_label': '手机通知'})


def _send(payload, *, store=None, character_id=None, kind='chat'):
    connection = HTTPSConnection('api.day.app', timeout=5)
    try:
        connection.request('POST', '/push', json.dumps(payload).encode('utf-8'),
                           {'Content-Type': 'application/json'})
        with connection.getresponse() as response:
            if response.status != 200:
                _record_failure(store, character_id, kind, 'http_error', response.status)
                return
            result = json.loads(response.read(4096))
            code = result.get('code') if isinstance(result, dict) else None
            if type(code) is not int:
                _record_failure(store, character_id, kind, 'unconfirmed')
            elif code != 200:
                _record_failure(store, character_id, kind, 'rejected', code)
    except (OSError, HTTPException, ValueError):
        _record_failure(store, character_id, kind, 'unconfirmed')
    finally:
        connection.close()


def _payload(cfg):
    if cfg is None:
        return None
    values = dotenv_values(env_file(cfg), interpolate=False, encoding='utf-8-sig')
    configured = (values.get('VEIL_BARK_TEST_LINK') or '').strip()
    if not configured:
        return None
    target = urlsplit(configured)
    key = target.path.split('/', 2)[1] if target.path.startswith('/') else ''
    if (target.scheme != 'https' or target.netloc.lower() != 'api.day.app'
            or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', key)):
        raise ValueError('Invalid Bark notification configuration')
    payload = {'device_key': key, 'title': cfg.name, 'body': '给你发了一条新消息', 'group': 'VEIL'}
    link = (values.get('VEIL_BARK_OPEN_URL') or '').strip()
    try:
        parts = urlsplit(link)
        if (parts.scheme in {'http', 'https'} and parts.hostname and not parts.username
                and not parts.password and not parts.query and not parts.fragment
                and parts.path in {'', '/'}):
            payload['url'] = link
    except ValueError:
        pass
    icon = (values.get('VEIL_BARK_ICON_URL') or '').strip()
    try:
        parts = urlsplit(icon)
        if (parts.scheme == 'https' and parts.hostname and parts.path.startswith('/')
                and not parts.username and not parts.password and not parts.query and not parts.fragment):
            payload['icon'] = icon
    except ValueError:
        pass
    return payload


def notify(cfg, kind, *, store=None):
    character_id = getattr(cfg, 'id', None)
    try:
        payload = _payload(cfg)
        if payload:
            Thread(target=_send, args=({**payload, 'body': KINDS[kind][1]},),
                   kwargs={'store': store, 'character_id': character_id, 'kind': kind},
                   daemon=True, name='veil-bark-push').start()
    except (OSError, RuntimeError, ValueError):
        _record_failure(store, character_id, kind, 'setup')


def for_wake(output, cfg, *, store=None):
    """Notify for each delivered chat bubble or confirmed danmaku."""

    @wraps(output)
    def deliver(message):
        output(message)
        if (getattr(message, 'message_id', None) and not getattr(message, 'is_error', False)
                and not getattr(message, 'virtual_card_event', None)):
            notify(cfg, 'chat', store=store)

    return deliver
