"""Private, authenticated loopback OneBot bridge; no client or account management."""

import asyncio
import json
import logging
import re
import time
import threading
from urllib.parse import urlsplit

import httpx

from veil.core.agent_types import UserError
from veil.integrations.qq_history import event_key


class ProtocolError(ValueError):
    pass


class UnsupportedOperation(ProtocolError):
    """The provider does not implement this operation."""


class NullSpaceList(ProtocolError):
    """SnowLuma rejected a successful QQ response with a null list."""


class UnknownDelivery(ProtocolError):
    """Call dispatched; receipt missing. Do not retry."""


def identifier(value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ProtocolError('Missing QQ identifier.')
    value = str(value).strip()
    if not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise ProtocolError('Invalid QQ identifier.')
    return value


class QQProtocol:
    def __init__(self, path):
        settings = json.loads(path.read_text(encoding='utf-8-sig'))
        self.account, self.owner = (identifier(settings[k]) for k in ('account', 'owner'))
        if self.account == self.owner:
            raise ProtocolError('The QQ role and owner must be different accounts.')
        for name, scheme in [('http', 'http'), ('ws', 'ws')]:
            url = settings[name]
            parsed = urlsplit(url)
            if (
                parsed.scheme != scheme
                or parsed.hostname not in {'127.0.0.1', '::1'}
                or not parsed.port
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
            ):
                raise ProtocolError('Configure a loopback QQ endpoint without credentials in its URL.')
            token = settings[name + '_token']
            if not isinstance(token, str) or not token.strip():
                raise ProtocolError('Both QQ endpoints require their own configured access token.')
            setattr(self, name + '_url', url.rstrip('/'))
            setattr(self, name + '_auth', {'Authorization': 'Bearer ' + token})
        self.audience = {'friends': 4, 'public': 1}.get(settings.get('audience'))
        if 'audience' in settings and self.audience is None:
            raise ProtocolError('Configure QQ Space audience as friends or public.')
        self.client = httpx.Client(
            base_url=self.http_url + '/',
            headers=self.http_auth,
            timeout=10,
            follow_redirects=False,
            trust_env=False,
        )

    def call(self, operation, parameters, *, write=False):
        started = time.monotonic()
        try:
            # Space reads and writes can outlast the normal QQ receipt window.
            options = {'timeout': httpx.Timeout(35, connect=5)} if 'qzone' in operation.split('_') else {}
            response = self.client.post(operation, json=parameters, **options)
            if response.status_code in (401, 403, 404, 405):
                error = UnsupportedOperation if response.status_code in (404, 405) else ProtocolError
                raise error(f'{operation}: HTTP {response.status_code}, refused or unsupported.')
            response.raise_for_status()
            body = response.json()
            if isinstance(body, dict) and body.get('status') == 'failed':
                if operation == 'get_qzone_msg_list' and body.get('retcode') == 100:
                    # SnowLuma includes a truncated preview rather than the original JSON object.
                    wording = body.get('wording') or body.get('message')
                    if (isinstance(wording, str) and wording.startswith('无法获取空间说说列表（响应结构异常）:')
                            and all(re.search(pattern, wording) for pattern in (
                                r'"code"\s*:\s*0\s*[,}]', r'"auth_flag"\s*:\s*0\s*[,}]',
                                r'"msglist"\s*:\s*null\s*[,}]',
                            ))):
                        raise NullSpaceList('QQ did not return the timeline list.')
                error = UnsupportedOperation if body.get("retcode") == 1404 else ProtocolError
                raise error(f'{operation}: protocol refused ({body.get("retcode")}).')
            if not isinstance(body, dict) or body.get('status') != 'ok' or body.get('retcode') != 0:
                raise ValueError('missing final receipt')
            return body.get('data')
        except ProtocolError:
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise ProtocolError(f'{operation}: not sent ({type(exc).__name__}).') from exc
        except (ValueError, httpx.HTTPError) as exc:
            err = UnknownDelivery if write else ProtocolError
            detail = 'no confirmed result' if write else 'read failed'
            raise err(f'{operation}: {detail} ({type(exc).__name__}).') from exc
        finally:
            logging.getLogger(__name__).debug('QQ %s completed in %.3fs', operation, time.monotonic() - started)

    def verify(self):
        account = self.call('get_login_info', {})
        if not isinstance(account, dict) or identifier(account.get('user_id')) != self.account:
            raise ProtocolError('The local QQ endpoint has a different account; nothing was sent.')


def incoming(event, account):
    if not isinstance(event, dict) or str(event.get('self_id')) != account:
        return None
    typ = event.get('post_type')
    if typ == 'message' and event.get('message_type') == 'private':
        parts = event.get('message')
        if not isinstance(parts, list):
            raise ProtocolError('Configure array message format on the QQ endpoint.')
        kind, remote = 'message', event.get('message_id')
        if not isinstance(remote, (int, str)) or not str(remote).strip():
            raise ProtocolError('QQ private message has no stable ID.')
        nickname = (event.get('sender') or {}).get('nickname') or ''
    elif typ == 'request' and event.get('request_type') == 'friend' and event.get('flag'):
        kind, remote, nickname = 'friend_request', event['flag'], ''
        parts = [{'type': 'text', 'data': {'text': str(event.get('comment') or '')}}]
    else:
        return None
    peer = identifier(event.get('user_id'))
    if typ == 'message' and str((event.get('sender') or {}).get('user_id', peer)) != peer:
        return None
    if peer == account:
        return None
    return (event_key(account, peer, kind, remote), peer, kind, remote, int(event['time']), str(nickname), parts)


class EventReceiver:
    """One listener, only while this role's builtin service is on."""

    def __init__(self, protocol, receive, drain, status):
        self.protocol, self.receive, self.drain, self.status = protocol, receive, drain, status
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=lambda: asyncio.run(self.run()), name='veil-qq', daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.stop_event.set()

    async def drain_pending(self, wake):
        await wake.wait()
        while not self.stop_event.is_set():
            wake.clear()
            try:
                await asyncio.to_thread(self.drain)
            except (OSError, KeyError, TypeError, ValueError, UserError) as exc:
                self.status(f'QQ local delivery unavailable: {type(exc).__name__}')
            try:
                await asyncio.wait_for(wake.wait(), timeout=1)
            except asyncio.TimeoutError:
                pass

    async def run(self):
        wake = asyncio.Event()
        delivery = asyncio.create_task(self.drain_pending(wake))
        try:
            await self.listen(wake)
        finally:
            delivery.cancel()
            await asyncio.gather(delivery, return_exceptions=True)

    async def listen(self, wake):
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=8, sock_connect=5, sock_read=8)
        pending = None
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            while not self.stop_event.is_set():
                try:
                    if pending is not None:
                        await asyncio.to_thread(self.receive, pending)
                        pending = None
                        wake.set()
                    await asyncio.to_thread(self.protocol.verify)
                    if self.stop_event.is_set():
                        return
                    async with session.ws_connect(
                        self.protocol.ws_url, headers=self.protocol.ws_auth, max_msg_size=8 * 1024 * 1024,
                        timeout=aiohttp.ClientWSTimeout(ws_receive=None, ws_close=2),
                    ) as ws:
                        self.status('')
                        wake.set()
                        while not self.stop_event.is_set():
                            try:
                                msg = await ws.receive(timeout=1)
                            except asyncio.TimeoutError:
                                continue
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                break
                            event = incoming(json.loads(msg.data), self.protocol.account)
                            if event and not self.stop_event.is_set():
                                pending = event
                                await asyncio.to_thread(self.receive, event)
                                pending = None
                                wake.set()
                except (OSError, aiohttp.ClientError, KeyError, TypeError, ValueError, TimeoutError, UserError) as exc:
                    self.status(f'QQ event stream unavailable: {type(exc).__name__}')
                await asyncio.to_thread(self.stop_event.wait, 3)
