"""Opt-in lock-screen reminders for messages and requests."""
from functools import wraps
from http.client import HTTPSConnection, HTTPException
import base64
import json
import logging
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock, Thread
from urllib.parse import urlsplit

from dotenv import dotenv_values

from veil.core.agent_types import UserError, now
from veil.core.runtime_env import env_file


FAILURE_LOG = 'phone-push-errors.jsonl'
_WEB_LOCK = Lock()
KINDS = {'chat': ('聊天消息', '给你发了一条新消息'), 'danmaku': ('弹幕', '给你发了一条弹幕'),
         'approval': ('授权申请', '有个申请待你确认')}
FAILURES = {'http_error': 'Bark 返回 HTTP {}，未确认送达。',
            'rejected': 'Bark 拒收，返回代码 {}。',
            'unconfirmed': '连接中断或返回无效，无法确认 Bark 是否收到。',
            'setup': '未发出：Bark 配置缺失有效地址，或读取配置、启动推送失败。',
            'web_rejected': '网页推送失败，未确认手机收到。'}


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
        channel = '网页' if reason == 'web_rejected' else 'Bark'
        yield issue(when, 'notification', 'bark_push_failed', 'error', f'{channel} {label}推送异常',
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


def _web_state_path(root, character):
    return Path(root) / character / 'web-push.json'


def _web_state(path, *, create=False):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        if not create:
            return None
    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    state = {'key': pem.decode('ascii'), 'subscription': None}
    _write_web_state(path, state)
    return state


def _write_web_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        out.write(json.dumps(state).encode('utf-8'))
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _subscription(body):
    endpoint, keys = body['endpoint'], body['keys']
    if not isinstance(endpoint, str) or len(endpoint) > 2048:
        raise ValueError
    url = urlsplit(endpoint)
    if (url.scheme != 'https' or not re.fullmatch(r'(?:[a-z0-9-]+\.)+push\.apple\.com', url.netloc)
            or not url.path.startswith('/') or url.fragment or any(ord(c) <= 32 for c in endpoint)):
        raise ValueError
    for name, size in (('p256dh', 65), ('auth', 16)):
        value = keys[name]
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
            raise ValueError
        binary = base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
        if len(binary) != size or (name == 'p256dh' and binary[0] != 4):
            raise ValueError
    return {'endpoint': endpoint, 'keys': {k: keys[k] for k in ('p256dh', 'auth')}}


def web_push_settings(root, character, body=None):
    from cryptography.hazmat.primitives import serialization

    path = _web_state_path(root, character)
    if body == {'test': True}:
        state = _web_state(path)
        if not state or not state.get('subscription'):
            return 409, {'error': '请先开启网页通知。'}
        if not _send_web(state, 'test', '测试通知'):
            return 502, {'error': '苹果未接受这条测试通知。'}
        return 200, {'ok': True}
    with _WEB_LOCK:
        if body is not None and (not isinstance(body, dict) or set(body) != {'subscription'}):
            raise ValueError
        subscription = None
        if body and body['subscription'] is not None:
            subscription = _subscription(body['subscription'])
        state = _web_state(path, create=True)
        if body is not None:
            state['subscription'] = subscription
            _write_web_state(path, state)
        key = serialization.load_pem_private_key(state['key'].encode('ascii'), password=None)
        public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return 200, {'public_key': base64.urlsafe_b64encode(public).decode('ascii').rstrip('='),
                     'subscribed': bool(state['subscription'])}


def _send_web(state, kind, title):
    from py_vapid import Vapid
    from pywebpush import webpush, WebPushException
    from requests import RequestException, Session

    class NoRedirect(Session):
        def post(self, url, **kwargs):
            return super().post(url, allow_redirects=False, **kwargs)

    subscription = _subscription(state['subscription'])
    try:
        vapid = Vapid.from_pem(state['key'].encode('ascii'))
        vapid.conf['no-strict'] = True
        with NoRedirect() as session:
            response = webpush(subscription_info=subscription, vapid_private_key=vapid,
                vapid_claims={'sub': 'https://github.com/yecays-ai/veil-agent'},
                data=json.dumps({'kind': kind, 'title': title, 'body': KINDS[kind][1]
                                 if kind != 'test' else '网页通知测试到了。'}, ensure_ascii=False),
                ttl=180, timeout=5, requests_session=session)
        return 200 <= response.status_code < 300
    except (RequestException, WebPushException):
        return False


def _deliver_web(state, cfg, kind, store):
    try:
        if _send_web(state, kind, cfg.name):
            return
    except (OSError, ValueError, KeyError, TypeError, ImportError):
        pass
    _record_failure(store, cfg.id, kind, 'web_rejected')


def notify(cfg, kind, *, store=None):
    character_id = getattr(cfg, 'id', None)
    root = getattr(store, 'root', None)
    try:
        if character_id and root:
            state = _web_state(_web_state_path(root, character_id))
            if state and state.get('subscription'):
                Thread(target=_deliver_web, args=(state, cfg, kind, store),
                       daemon=True, name='veil-web-push').start()
                return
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
