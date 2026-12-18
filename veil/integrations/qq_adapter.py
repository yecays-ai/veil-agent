"""Bind QQ's inbound listener and social tools to one existing Hub, Chat and MCP switch."""

import contextvars
from datetime import datetime
import json
import threading
import time

from veil.chat.attachment_utils import CaptureToolResult, inspect_attachment
from veil.core.agent_types import RequestFailed, UserError
from veil.integrations.qq_history import QQHistory, event_key
from veil.integrations.qq_protocol import EventReceiver, ProtocolError, QQProtocol, UnknownDelivery
from veil.integrations.qq_social import Social, compact_parts, encode_image, external_image

call_identity = contextvars.ContextVar('qq_tool_call', default=None)


class QQAdapter(Social):
    def __init__(self, hub, path):
        self.hub = hub
        self.protocol = QQProtocol(path)
        self.history = QQHistory(hub.chat.store, hub.chat.cfg.id, self.protocol.account)
        self.audience = self.protocol.audience
        self.lock = threading.RLock()
        self.receiver = None
        self.error = 'QQ is off.'

    def set_enabled(self, enabled):
        previous = None
        with self.lock:
            if enabled and self.receiver is None:
                self.error = 'Connecting to the configured QQ account.'
                self.receiver = EventReceiver(self.protocol, self.receive, self.drain, self.status)
                self.receiver.start()
            elif not enabled and self.receiver is not None:
                previous, self.receiver = self.receiver, None
                previous.close()
                self.error = 'QQ is off.'
        if previous:
            previous.thread.join(timeout=3)

    def close(self):
        self.set_enabled(False)
        self.protocol.client.close()

    def status(self, error):
        with self.lock:
            if self.receiver:
                self.error = error

    def active(self):
        return self.receiver is not None

    def receive(self, event):
        key, peer, kind, remote, stamp, nickname, parts = event
        with self.lock:
            if not self.active():
                return
            state = 'pending' if peer == self.protocol.owner and kind == 'message' else 'unread'
            self.history.add(key, peer, kind, remote, stamp, nickname, parts, state)

    def drain(self):
        for row in self.history.pending():
            if not self.active():
                return
            if row['kind'] == 'sent':
                self.project(row)
                continue
            if row['kind'] != 'message' or row['peer'] != self.protocol.owner:
                continue
            text, pictures = compact_parts(row['parts'])
            media = []
            for index, url in enumerate(pictures):
                try:
                    raw, mime = external_image(url)
                    name = f'qq-{index + 1}.{mime.split("/")[-1]}'
                    saved = self.hub.media.save_media(mime, raw, name, upload_id=row['key'])
                except (ValueError, OSError):
                    saved = None
                if saved:
                    media.append(saved['id'])
                else:
                    text = text.replace(f'[QQ image {index + 1}]', f'[QQ image {index + 1} unavailable]')
            with self.lock:
                if not self.active():
                    return
                self.history.state(row['key'], 'submitting')
                result = self.hub.submit(
                    text,
                    row['key'],
                    media[0] if len(media) == 1 else media or None,
                    source='qq',
                    received=datetime.fromtimestamp(row['stamp']).astimezone().isoformat(),
                )
                if result == 'busy':
                    self.history.state(row['key'], 'pending')
                    return
                self.history.state(
                    row['key'], 'admitted' if result in ('accepted', 'duplicate') else f'failed:{result}'
                )

    def read(self, operation, params):
        self.protocol.verify()
        with self.lock:
            if not self.active():
                raise ProtocolError('QQ is off.')
            return self.protocol.call(operation, params)

    def write(
        self, operation, params, *, peer=None, parts=(), asset_rows=(), message=False, project=False, main=None
    ):
        call = call_identity.get()
        if not call:
            raise ProtocolError('Missing operation identity; nothing was sent.')
        peer = peer or self.protocol.account
        key = event_key(self.protocol.account, peer, operation, call)
        self.protocol.verify()
        with self.lock:
            if not self.active():
                raise ProtocolError('QQ is off.')
            if not self.history.add(
                key,
                peer,
                'sent' if message else operation,
                '',
                int(time.time()),
                '',
                [*parts, *({'type': 'attachment', 'data': row} for row in asset_rows)],
                'unknown',
                main=main,
            ):
                old = self.history.by_key(key)
                if old['state'] in ('accepted', 'pending', 'projected'):
                    return {'receipt': old['state'], 'message_id': old['remote'], 'reference': key}
                raise UnknownDelivery(
                    'This operation was already attempted; inspect the original receipt instead of resending.'
                )
            try:
                data = self.protocol.call(operation, params, write=True)
                mid = data.get('message_id') if isinstance(data, dict) else None
                if message and (isinstance(mid, bool) or not isinstance(mid, (str, int)) or not str(mid)):
                    raise UnknownDelivery('The QQ endpoint gave no message ID; do not resend.')
            except UnknownDelivery:
                raise
            except ProtocolError:
                self.history.state(key, 'failed')
                raise
            self.history.state(
                key, 'pending' if project or main else 'accepted', str(mid) if mid is not None else None
            )
            if project:
                try:
                    self.project(self.history.by_key(key))
                except (OSError, UserError):
                    return {
                        'receipt': 'accepted',
                        'data': data,
                        'reference': key,
                        'shared_timeline': 'pending; do not resend',
                    }
            return {'receipt': 'accepted', 'data': data, 'reference': key}

    def send_dm(self, peer, text, parts, assets, *, project=True, main=None):
        if not any(p['type'] == 'text' for p in parts) and not assets:
            raise ProtocolError('An empty message cannot be sent.')
        owner = peer == self.protocol.owner
        media_rows = []
        if project:
            for raw, mime, filename in assets:
                meta = inspect_attachment(filename, raw)
                row = self.hub.media.save_attachment({**meta, 'data': raw})
                if not row:
                    raise ProtocolError('The QQ attachment could not be saved; not sent.')
                media_rows.append(row)
        wire = [*parts, *({'type': 'image', 'data': {'file': encode_image(raw)}} for raw, _, _ in assets)]
        return self.write(
            'send_private_msg',
            {'user_id': int(peer), 'message': wire},
            peer=peer,
            parts=parts,
            message=True,
            project=project and owner,
            asset_rows=media_rows,
            main=main,
        )

    def command_output(self, message_id, local_output):
        """Return the existing command's own response, not other console or activity output."""
        part = 0

        def publish(value):
            nonlocal part
            local_output(value)
            part += 1
            token = call_identity.set(f'command:{message_id}:{part}')
            try:
                self.send_dm(
                    self.protocol.owner,
                    str(value),
                    [{'type': 'text', 'data': {'text': str(value)}}],
                    [],
                    project=False,
                )
            except (OSError, ValueError) as exc:
                local_output(f'QQ 命令已处理；回执发送未确认：{exc}')
            finally:
                call_identity.reset(token)

        return publish

    def deliver_reply(self, event):
        token = call_identity.set('reply:' + event['message_id'])
        try:
            text = event['content']
            found = self.hub.sticker_library.resolve_marker(text) if self.hub.sticker_library else None
            pictures = []
            if found:
                pictures.append(self.sticker_picture(found))
            for item in event.get('attachments', []):
                info = self.hub.media.attachment_info(item['id'])
                if not info or not info.get('mime', '').startswith('image/'):
                    raise ProtocolError('This QQ adapter only delivers image attachments.')
                from veil.chat.attachment_utils import read_attachment

                data = read_attachment(self.hub.media.root, info)
                if not data:
                    raise ProtocolError('The attached picture no longer exists.')
                pictures.append((data[1], info['mime'], info['name']))
            main = {
                k: event[k]
                for k in (
                    'message_id',
                    'request_id',
                    'content',
                    'attachments',
                    'time',
                    'reply_to',
                    'origin',
                    'media',
                    'virtual_card',
                    'memory_refs',
                )
                if k in event
            }
            with self.lock:
                result = self.send_dm(
                    self.protocol.owner,
                    text,
                    [] if found else [{'type': 'text', 'data': {'text': text}}],
                    pictures,
                    project=False,
                    main=main,
                )
                event.update(
                    source='qq',
                    qq_message_id=str((result.get('data') or {}).get('message_id') or result.get('message_id')),
                )
                self.hub.chat.store.append(self.hub.chat.path, event)
                self.history.state(result['reference'], 'projected')
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise RequestFailed(f'QQ 回执：{exc}') from exc
        finally:
            call_identity.reset(token)

    def project(self, row):
        chat = self.hub.chat
        with self.lock:
            main = row.get('main') or {}
            key = main.get('message_id', row['key'])
            if not any(m.get('message_id') == key for m in chat.store.read_incremental(chat.path)):
                text = ''.join(p['data'].get('text', '') for p in row['parts'] if p.get('type') == 'text')
                attachments = [p['data'] for p in row['parts'] if p.get('type') == 'attachment']
                event = {
                    'role': 'assistant',
                    'origin': 'reply',
                    'source': 'qq',
                    'content': text,
                    'message_id': key,
                    'request_id': key,
                    'qq_message_id': row['remote'],
                    **main,
                }
                if attachments:
                    event['attachments'] = attachments
                chat._save_prepared_message(event, self.hub.output, track=False)
            self.history.state(row['key'], 'projected')

    def invoke(self, name, args, approval, *, should_stop=None):
        try:
            if not self.active() or (should_stop and should_stop()):
                raise ProtocolError('QQ operation stopped before dispatch.')
            if name not in {t.name for t in self.tools}:
                raise ProtocolError('Unknown QQ tool.')
            value = getattr(self, name)(args)
            if not isinstance(value, CaptureToolResult):
                value = json.dumps(value, ensure_ascii=False)
            return value, '成功', 'qq:' + name
        except UnknownDelivery as exc:
            return str(exc), '结果未知', 'qq:' + name
        except (OSError, KeyError, TypeError, ValueError, UserError) as exc:
            return str(exc), '出错', 'qq:' + name


def bind_qq(hub, chat):
    path = chat.store.root / chat.cfg.id / 'qq-account.json'
    if not path.is_file() or not (chat.cfg.tools or {}).get('enabled', True):
        return
    try:
        hub.qq = chat.qq = QQAdapter(hub, path)
    except (OSError, KeyError, TypeError, ValueError):
        chat.mcp_services._record_error('qq', 'Invalid private QQ account configuration; connection not started.')
        return
    chat.mcp_services.register_adapter('qq', hub.qq)
