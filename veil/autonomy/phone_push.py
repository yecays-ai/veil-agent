"""Opt-in lock-screen reminders for messages and requests."""
from functools import wraps
from http.client import HTTPSConnection, HTTPException
import json
import logging
import re
from threading import Lock, Thread
from urllib.parse import urlsplit

from dotenv import dotenv_values

from veil.core.runtime_env import env_file


def _send(payload):
    connection = HTTPSConnection('api.day.app', timeout=5)
    try:
        connection.request('POST', '/push', json.dumps(payload).encode('utf-8'),
                           {'Content-Type': 'application/json'})
        with connection.getresponse() as response:
            if response.status != 200:
                logging.warning('Bark phone notification rejected (HTTP %s)', response.status)
    except (OSError, HTTPException):
        logging.warning('Bark phone notification unavailable')
    finally:
        connection.close()


def _payload(cfg):
    if cfg is None:
        return None
    values = dotenv_values(env_file(cfg), interpolate=False, encoding='utf-8-sig')
    try:
        target = urlsplit((values.get('VEIL_BARK_TEST_LINK') or '').strip())
        if target.scheme != 'https' or target.netloc.lower() != 'api.day.app':
            return None
    except ValueError:
        return None
    key = target.path.split('/', 2)[1] if target.path.startswith('/') else ''
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', key):
        return None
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


def notify(cfg, kind):
    body = {'chat': '给你发了一条新消息', 'danmaku': '给你发了一条弹幕',
            'approval': '有个申请待你确认'}[kind]
    try:
        payload = _payload(cfg)
        if payload:
            Thread(target=_send, args=({**payload, 'body': body},), daemon=True, name='veil-bark-push').start()
    except (OSError, RuntimeError, ValueError):
        logging.warning('Bark phone notification could not start')


def for_wake(output, cfg):
    """Only the first chat bubble or confirmed danmaku in the wake rings."""
    sent = False
    lock = Lock()

    def notify_once(kind):
        nonlocal sent
        with lock:
            if sent:
                return
            sent = True
        notify(cfg, kind)

    @wraps(output)
    def deliver(message):
        output(message)
        if (getattr(message, 'message_id', None) and not getattr(message, 'is_error', False)
                and not getattr(message, 'virtual_card_event', None)):
            notify_once('chat')

    deliver.notify_danmaku = lambda: notify_once('danmaku')
    return deliver
