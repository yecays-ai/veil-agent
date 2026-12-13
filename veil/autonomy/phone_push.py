"""Opt-in lock-screen reminders for messages and requests."""
import base64
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Thread
from urllib.parse import urlsplit

from veil.core.agent_types import UserError, now
from veil.core.runtime_env import exclusive_file_lock


FAILURE_LOG = 'phone-push-errors.jsonl'
KINDS = {'chat': ('聊天消息', '给你发了一条新消息'), 'danmaku': ('弹幕', '给你发了一条弹幕'),
         'popup': ('弹窗', '给你发了一个弹窗'), 'approval': ('授权申请', '有个申请待你确认'),
         'interaction': ('互动提醒', '和你有一条新的消息互动')}
TITLE_ONLY_KINDS = {'chat', 'danmaku'}
FAILURES = {'http_error': 'Bark 返回 HTTP {}，未确认送达。',
            'rejected': 'Bark 拒收，返回代码 {}。',
            'unconfirmed': '连接中断或返回无效，无法确认 Bark 是否收到。',
            'setup': '未发出：读取网页推送配置或启动发送失败。',
            'web_rejected': '网页推送失败，未确认手机收到。'}


def _record_failure(store, character_id, kind, reason, status=None):
    logging.warning('Phone notification %s (%s)', reason, status)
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
        channel = '网页' if reason in {'web_rejected', 'setup'} else 'Bark'
        yield issue(when, 'notification', 'web_push_failed' if channel == '网页' else 'bark_push_failed',
                    'error', f'{channel} {label}推送异常',
                    detail=FAILURES[reason].format(status if type(status) is int else '未知'),
                    extra={'module_label': '手机通知'})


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


def _binding(subscription):
    return hashlib.sha256(subscription['endpoint'].encode()).hexdigest() if subscription else None


def record_phone_view(hub, value, after):
    binding, separator, view = value.partition(':')
    if not separator or view not in {'chat', 'other'} or not re.fullmatch('[0-9a-f]{64}', binding):
        return
    with hub.cond:
        hub.phone_view = (binding, view == 'chat', min(after, hub.last_event_id), time.monotonic())
        hub.cond.notify_all()


def _phone_saw_message(hub, event_id, binding):
    # An existing phone poll is the only signal. Wait for its next cursor to confirm this
    # specific message, rather than dropping a notification because the page was just visible.
    def current():
        seen, visible, after, stamp = getattr(hub, 'phone_view', (None, False, 0, 0))
        return seen == binding and visible and time.monotonic() - stamp < 2, after

    with hub.cond:
        visible, _ = current()
        if not visible:
            return False
        hub.cond.wait_for(lambda: not current()[0] or current()[1] >= event_id, timeout=2)
        visible, after = current()
        return visible and after >= event_id


def web_push_settings(root, character, body=None):
    from cryptography.hazmat.primitives import serialization

    path = _web_state_path(root, character)
    with exclusive_file_lock(path.with_suffix('.lock')):
        if body == {'test': True}:
            state = _web_state(path)
            if not state or not state.get('subscription'):
                return 409, {'error': '请先开启网页通知。'}
            status = _send_checked(path, state, 'test', '测试通知')
            if status in (404, 410):
                return 410, {'error': '通知订阅已失效，请重新开启。'}
            if not 200 <= status < 300:
                return 502, {'error': '苹果未接受这条测试通知。'}
            return 200, {'ok': True}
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
                     'subscribed': bool(state['subscription']), 'binding': _binding(state['subscription'])}


def _send_web(state, kind, title, approval=None, body=None):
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
                data=json.dumps({'kind': kind, 'title': title, 'body': '网页通知测试到了。' if kind == 'test' else (
                                     str(body)[:160] if isinstance(body, str) and body.strip() else
                                     '' if kind in TITLE_ONLY_KINDS else KINDS[kind][1]),
                                 **({'approval': approval} if approval else {})}, ensure_ascii=False),
                ttl=180, timeout=5, requests_session=session)
        return response.status_code
    except WebPushException as exc:
        return exc.response.status_code if exc.response is not None else 0
    except RequestException:
        return 0


def _send_checked(path, state, kind, title, approval=None, body=None):
    status = _send_web(state, kind, title, approval, body)
    if status in (404, 410):
        state['subscription'] = None
        _write_web_state(path, state)
    return status


def _deliver_web(path, previous, cfg, kind, store, approval, view=None, body=None):
    if view and _phone_saw_message(*view, _binding(previous)):
        return False
    status = 0
    try:
        with exclusive_file_lock(path.with_suffix('.lock')):
            state = _web_state(path)
            if not state or state.get('subscription') != previous:
                return False  # Closed or replaced before this job started.
            status = _send_checked(path, state, kind, KINDS[kind][1] if kind in TITLE_ONLY_KINDS else KINDS[kind][0],
                                   approval, body)
            if 200 <= status < 300:
                return True
    except (OSError, ValueError, KeyError, TypeError, ImportError):
        pass
    _record_failure(store, cfg.id, kind, 'web_rejected', status)
    return False


def send_screen_notice(cfg, kind, store):
    path = _web_state_path(store.root, cfg.id)
    try:
        state = _web_state(path)
        if state and state.get('subscription'):
            return _deliver_web(path, state['subscription'], cfg, kind, store, None)
    except (OSError, ValueError):
        _record_failure(store, cfg.id, kind, 'setup')
    return False


def notify(cfg, kind, *, store=None, approval=None, view=None, body=None):
    character = getattr(cfg, 'id', None)
    root = getattr(store, 'root', None)
    if not character or root is None:
        return
    try:
        path = _web_state_path(root, character)
        state = _web_state(path)
        if state and state.get('subscription'):
            Thread(target=_deliver_web, args=(path, state['subscription'], cfg, kind, store, approval, view, body),
                   daemon=True, name='veil-web-push').start()
    except (OSError, RuntimeError, ValueError):
        _record_failure(store, character, kind, 'setup')
