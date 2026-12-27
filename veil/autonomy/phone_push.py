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
         'interaction': ('互动提醒', '和你有一条新的消息互动'), 'screen_share': ('手机截图申请', '想查看你的手机屏幕。')}
TITLE_ONLY_KINDS = {'chat', 'danmaku'}
FAILURES = {'setup': '未发出：读取网页推送配置或启动发送失败。',
            'web_rejected': '网页推送失败，未确认手机收到。'}


def _record_failure(store, character_id, kind, reason, status=None):
    logging.warning('Phone notification %s (%s)', reason, status)
    if store is not None and character_id:
        try:
            store.append(f'{character_id}/{FAILURE_LOG}', {
                'time': now(), 'kind': kind, 'reason': reason, 'status': status,
            })
        except (OSError, UserError):
            logging.warning('Could not record web push notification failure')


def failure_issues(rows, cutoff, parse_time, issue):
    for row in rows:
        when = parse_time(row.get('time'))
        reason, kind = row.get('reason'), row.get('kind')
        if when is None or when < cutoff or not isinstance(reason, str) or reason not in FAILURES:
            continue
        label = KINDS.get(kind, ('通知', ''))[0] if isinstance(kind, str) else '通知'
        yield issue(when, 'notification', 'web_push_failed',
                    'error', f'网页 {label}推送异常',
                    detail=FAILURES[reason],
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


def has_subscription(root, character):
    try:
        return bool((_web_state(_web_state_path(root, character)) or {}).get('subscription'))
    except (OSError, ValueError, TypeError, AttributeError):
        return False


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
    binding, _, receipt = value.partition(':')
    generation, _, receipt = receipt.partition(':')
    view, _, ids = receipt.partition(':')
    if view not in {'live', 'chat', 'other'} or not re.fullmatch('[0-9a-f]{64}', binding):
        return
    try:
        if float(generation) != hub.started_at:
            return
    except ValueError:
        return
    with hub.cond:
        limit = min(after, hub.last_event_id)
        rendered = {int(item) for item in ids.split(',')[:32]
                    if re.fullmatch('[0-9]{1,16}', item) and int(item) <= limit}
        hub.phone_view = (binding, view, rendered, time.monotonic(), limit)
        hub.cond.notify_all()


def _phone_saw_message(hub, event_id, binding, *, ordinary_chat=False):
    # The live edge can already have the event queued for its reveal animation.
    # Otherwise require that the actual message is visible in the viewport.
    def decision():
        receipt = getattr(hub, 'phone_view', None)
        seen, mode, rendered, stamp, cursor = receipt or (None, 'other', (), 0, 0)
        if seen == binding and time.monotonic() - stamp < 2:
            if mode != 'other' and (event_id in rendered or (mode == 'live' and event_id <= cursor)):
                return True
            # A receipt without this message only counts if it arrived while waiting.
            if ordinary_chat and receipt is before:
                return None
            if ordinary_chat or mode == 'other':
                return mode != 'other'
        return None

    with hub.cond:
        before = getattr(hub, 'phone_view', None)
        hub.cond.wait_for(lambda: decision() is not None, timeout=2)
        return decision() is True


def web_push_settings(root, character, body=None):
    from cryptography.hazmat.primitives import serialization

    path = _web_state_path(root, character)
    with exclusive_file_lock(path.with_suffix('.lock')):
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
                data=json.dumps({'kind': kind, 'title': title, 'body': (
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
    if view and _phone_saw_message(*view, _binding(previous), ordinary_chat=kind == 'chat'):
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
