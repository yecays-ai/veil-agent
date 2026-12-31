"""Bind QQ's inbound listener and social tools to one existing Hub, Chat and MCP switch."""

import contextvars
import json
import threading
import time
from contextlib import contextmanager
from datetime import datetime

from veil.chat.attachment_utils import CaptureToolResult, inspect_attachment
from veil.core.agent_types import RequestFailed, UserError, now
from veil.integrations.qq_history import QQHistory, event_key
from veil.integrations.qq_protocol import (
    EventReceiver,
    ProtocolError,
    QQProtocol,
    UnknownDelivery,
)
from veil.integrations.qq_social import (
    Social,
    compact_parts,
    encode_image,
    external_image,
    space_request,
)

call_identity = contextvars.ContextVar('qq_tool_call', default=None)
autonomous_message = contextvars.ContextVar('qq_autonomous_message', default=None)
stop_requested = contextvars.ContextVar('qq_stop_requested', default=None)


class QQAdapter(Social):
    subagent_readable = False

    @staticmethod
    def needs_checkpoint(name, args):
        if name == 'browse':
            return isinstance(args, dict) and args.get('view') == 'unread'
        return name != 'picture' and not (
            name == 'space' and isinstance(args, dict) and args.get('action') in ('feeds', 'timeline', 'detail')
        )

    def __init__(self, hub, path):
        self.hub = hub
        self.protocol = QQProtocol(path)
        self.history = QQHistory(hub.chat.store, hub.chat.cfg.id, self.protocol.account)
        self.audience = self.protocol.audience
        self.space_comment_page = None
        self.lock = threading.RLock()
        self.projection = threading.Lock()
        self.drain_lock = threading.Lock()
        self.receiver = None
        self.error = 'QQ is off.'

    @contextmanager
    def tool_context(self, request_id, tool_call_id, autonomy_run_id=None):
        identity = call_identity.set(f'{request_id}:{tool_call_id}' if request_id and tool_call_id else None)
        scope = space_request.set(request_id or None)
        autonomous = autonomous_message.set(
            {'autonomy_run_id': autonomy_run_id, 'autonomy_tool_call_id': tool_call_id} if autonomy_run_id else None)
        try:
            yield
        finally:
            call_identity.reset(identity)
            space_request.reset(scope)
            autonomous_message.reset(autonomous)

    def set_enabled(self, enabled):
        with self.lock:
            if enabled and self.receiver is None:
                self.error = 'Connecting to the configured QQ account.'
                receiver = EventReceiver(self.protocol, lambda event: self.receive(event, receiver),
                                         lambda: self.drain(receiver), lambda error: self.status(error, receiver))
                self.receiver = receiver
                receiver.start()
            elif not enabled and self.receiver is not None:
                previous, self.receiver = self.receiver, None
                self.space_comment_page = None
                previous.close()
                self.error = 'QQ is off.'

    def close(self):
        with self.lock:
            receiver = self.receiver
            self.set_enabled(False)
        if receiver:
            receiver.thread.join(timeout=3)
        self.protocol.client.close()

    def status(self, error, receiver=None):
        with self.lock:
            if self.receiver and (receiver is None or self.receiver is receiver):
                self.error = error

    def active(self):
        return self.receiver is not None

    def receive(self, event, receiver=None):
        key, peer, kind, remote, stamp, nickname, parts = event
        with self.lock:
            if not self.active() or (receiver is not None and self.receiver is not receiver):
                return
            state = 'pending' if peer == self.protocol.owner and kind == 'message' else 'unread'
            self.history.add(key, peer, kind, remote, stamp, nickname, parts, state)

    def reply_route(self, message_id):
        return ['qq', *(self.history.reply_route(message_id) or ())]

    def command_binding_matches(self, message_id):
        return self.history.reply_route(message_id) == (self.protocol.account, self.protocol.owner)

    def check_reply(self, route, request_id):
        binding = tuple(route[1:])
        if binding != (self.protocol.account, self.protocol.owner):
            raise RequestFailed('原 QQ 回复没有发送：原绑定账号已变更或未连接。')
        if not self.active():
            raise RequestFailed('QQ 已关闭，未运行这条 QQ 回复。')
        if self.history.reply_uncertain(request_id, binding):
            raise RequestFailed('这条 QQ 回复的回执还没确认，没有重发。')

    def drain(self, receiver=None):
        with self.drain_lock:
            self._drain(receiver)
            with self.lock:
                if self.error.startswith('QQ local delivery unavailable:'):
                    self.status('', receiver)

    def _drain(self, receiver):
        for row in self.history.pending(self.protocol.owner):
            if not self.active() or (receiver is not None and self.receiver is not receiver):
                return
            if row['kind'] == 'sent':
                self.project(row)
                continue
            recovered = {}
            if row['state'] == 'submitting':
                chat = self.hub.chat
                latest = next((r for r in reversed(chat.store.read_incremental(
                    f'{chat.cfg.id}/incoming-submissions.jsonl')) if r.get('message_id') == row['key']), None)
                if latest and (latest.get('state'), latest.get('reason')) != ('failed', 'stopped'):
                    self.history.state(row['key'], 'admitted')
                    continue
                with self.hub.media.lock:
                    recovered = {
                        str(r.get('name', '')).split('.')[0]: r
                        for r in self.hub.media.index.values()
                        if r.get('request_id') == row['key'] and (self.hub.media.root / r['filename']).is_file()
                    }
            else:
                self.history.state(row['key'], 'submitting')
            text, pictures = compact_parts(row['parts'])
            media = []
            for index, url in enumerate(pictures):
                if saved := recovered.get(f'qq-{index + 1}'):
                    media.append(saved['id'])
                    continue
                try:
                    raw, mime = external_image(url)
                except (ValueError, OSError):
                    text = text.replace(f'[QQ image {index + 1}]', f'[QQ image {index + 1} unavailable]')
                    continue
                name = f'qq-{index + 1}.{mime.split("/")[-1]}'
                saved = self.hub.media.save_media(mime, raw, name, upload_id=row['key'])
                if saved:
                    saved = self.hub.media.commit_media(saved['id'], row['key'], None)
                if not saved:
                    raise UserError('QQ image could not be saved locally; the message is still pending.')
                media.append(saved['id'])
            if not self.active() or (receiver is not None and self.receiver is not receiver):
                return
            result = self.hub.submit(
                text,
                row['key'],
                media[0] if len(media) == 1 else media or None,
                source='qq',
                received=datetime.fromtimestamp(row['stamp']).astimezone().isoformat(),
            ).status
            if result in ('storage', 'media_storage'):
                raise UserError('QQ submission could not be saved locally; the message is still pending.')
            if result in ('busy', 'stopped'):
                return
            self.history.state(
                row['key'], 'admitted' if result in ('accepted', 'duplicate') else f'failed:{result}'
            )

    def read(self, operation, params):
        with self.lock:
            receiver = self.receiver
            if receiver is None:
                raise ProtocolError('QQ is off.')
        self.protocol.verify()
        self.check_stop()
        if self.receiver is not receiver:
            raise ProtocolError('QQ was turned off during the read.')
        result = self.protocol.call(operation, params)
        self.check_stop()
        with self.lock:
            if self.receiver is not receiver:
                raise ProtocolError('QQ was turned off during the read.')
        return result

    def write(
        self, operation, params, *, peer=None, parts=(), asset_rows=(), message=False, project=False, main=None
    ):
        call = call_identity.get()
        if not call:
            raise ProtocolError('Missing operation identity; nothing was sent.')
        peer = peer or self.protocol.account
        key = event_key(self.protocol.account, peer, operation, call)
        with self.lock:
            receiver = self.receiver
            if receiver is None:
                raise ProtocolError('QQ is off.')
        self.protocol.verify()
        self.check_stop()
        with self.lock:
            if self.receiver is not receiver:
                raise ProtocolError('QQ was turned off before sending.')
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
                autonomy=autonomous_message.get() if project else None,
            ):
                old = self.history.by_key(key)
                if old['state'] in ('accepted', 'pending', 'projected'):
                    return {'receipt': old['state'], 'message_id': old['remote'], 'reference': key}
                if old['state'] == 'failed':
                    raise ProtocolError('This QQ operation already failed; nothing was resent.')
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
        try:
            self.history.state(
                key, 'pending' if project or main else 'accepted', str(mid) if mid is not None else None
            )
        except (OSError, UserError) as exc:
            raise UnknownDelivery('QQ accepted the operation but the local receipt could not be saved; do not resend.') from exc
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

    def send_dm(self, peer, parts, assets, *, project=True, main=None):
        if not any(p['type'] == 'text' for p in parts) and not assets:
            raise ProtocolError('An empty message cannot be sent.')
        owner = peer == self.protocol.owner
        media_rows = []
        if project:
            for raw, _mime, filename in assets:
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
                    [{'type': 'text', 'data': {'text': str(value)}}],
                    [],
                    project=False,
                )
            except (OSError, ValueError) as exc:
                local_output(f'QQ 命令已处理；回执发送未确认：{exc}')
            finally:
                call_identity.reset(token)

        return publish

    def deliver_reply(self, event, reply_origin=None):
        event.setdefault('time', now())
        if reply_origin is not None:
            event['reply_origin'] = reply_origin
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
            chat = self.hub.chat
            ref = event_key(self.protocol.account, self.protocol.owner, 'send_private_msg', call_identity.get())
            relative = f'{chat.cfg.id}/qq-pending/{ref}.json'
            staged = chat.store.root / relative
            # The public receipt archive holds only a pointer. The complete, role-private chat
            # event lives in an atomic temporary file until the existing timeline takes it.
            if not staged.exists():
                chat.store.replace(relative, event)
            try:
                result = self.send_dm(
                    self.protocol.owner,
                    [] if found else [{'type': 'text', 'data': {'text': text}}],
                    pictures,
                    project=False,
                    main={'message_id': event['message_id'],
                          'request_id': event.get('reply_origin') or event.get('request_id')},
                )
                row = self.history.by_key(result['reference'])
                event.update(source='qq', qq_message_id=row['remote'])
                self.project(row)
            finally:
                row = self.history.by_key(ref)
                if not row or row.get('state') not in ('pending', 'unknown'):
                    staged.unlink(missing_ok=True)
        except (OSError, KeyError, TypeError, ValueError, UserError) as exc:
            raise RequestFailed(f'QQ 回执：{exc}') from exc
        finally:
            call_identity.reset(token)

    def withdraw_main(self, message_id, remote):
        peer = self.protocol.owner
        receipt = self.history.sent_to_main(message_id, peer, remote) if remote else None
        if not receipt:
            raise ProtocolError('The original QQ delivery does not belong to this binding.')
        self.withdraw_private(peer, receipt['key'], sync_main=False)

    def withdraw_private(self, peer, ref, *, sync_main=True):
        row = self.history.by_key(ref)
        if (not row or row['kind'] != 'sent' or row['peer'] != peer
                or row['state'] not in ('accepted', 'pending', 'projected', 'recalled')):
            raise ProtocolError('Choose an accepted message you sent in this QQ conversation.')
        try:
            message_id = int(row['remote'])
            if not -(2 ** 31) <= message_id < 2 ** 31:
                raise ValueError('message ID out of range')
        except ValueError as exc:
            raise ProtocolError('The original QQ message has no usable withdrawal ID.') from exc

        if row['state'] != 'recalled':
            token = call_identity.set('withdraw:' + ref)
            try:
                self.write('delete_msg', {'message_id': message_id}, peer=peer)
            finally:
                call_identity.reset(token)
        with self.projection:
            current = self.history.by_key(ref)
            if current['state'] != 'recalled':
                self.history.state(ref, 'recalled')
            if sync_main and peer == self.protocol.owner:
                chat = self.hub.chat
                local_id = (row.get('main') or {}).get('message_id', ref)
                from veil.chat.message_actions import (
                    finish_message_recall,
                    publish_own_recall,
                )
                original = finish_message_recall(chat, local_id, 'assistant', qq_message_id=row['remote'])
                if original:
                    publish_own_recall(chat, original)
            if row.get('main'):
                chat = self.hub.chat
                (chat.store.root / chat.cfg.id / 'qq-pending' / (ref + '.json')).unlink(missing_ok=True)
        return {'receipt': 'accepted', 'reference': ref, 'withdrawn': True}

    def project(self, row):
        chat = self.hub.chat
        with self.projection:
            if (self.history.by_key(row['key']) or {}).get('state') == 'recalled':
                return
            main = row.get('main') or {}
            key = main.get('message_id', row['key'])
            if not any(m.get('message_id') == key for m in chat.store.read_incremental(chat.path)):
                text = ''.join(p['data'].get('text', '') for p in row['parts'] if p.get('type') == 'text')
                attachments = [p['data'] for p in row['parts'] if p.get('type') == 'attachment']
                if main:
                    staged = chat.store.root / chat.cfg.id / 'qq-pending' / (row['key'] + '.json')
                    event = json.loads(staged.read_text(encoding='utf-8'))
                    if event.get('message_id') != key:
                        raise ProtocolError('The locally staged QQ reply does not match its receipt.')
                    event.update(source='qq', qq_message_id=row['remote'])
                else:
                    event = {
                        'role': 'assistant',
                        'origin': 'reply',
                        'source': 'qq',
                        'content': text,
                        'message_id': key,
                        'request_id': key,
                        'qq_message_id': row['remote'],
                        **(row.get('autonomy') or {}),
                    }
                    if attachments:
                        event['attachments'] = attachments
                from veil.chat.delivery import save_message
                save_message(chat, event, self.hub.output, track=False)
            self.history.state(row['key'], 'projected')
            if main:
                (chat.store.root / chat.cfg.id / 'qq-pending' / (row['key'] + '.json')).unlink(missing_ok=True)

    @staticmethod
    def check_stop():
        if (stopping := stop_requested.get()) and stopping():
            raise ProtocolError('QQ operation stopped.')

    def invoke(self, name, args, approval, *, should_stop=None):
        token = stop_requested.set(should_stop)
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
        except ProtocolError as exc:
            # A missing response to a dispatched write was handled as UnknownDelivery above.
            return str(exc), '被拒绝' if self.needs_checkpoint(name, args) else '出错', 'qq:' + name
        except (OSError, KeyError, TypeError, ValueError, UserError) as exc:
            return str(exc), '出错', 'qq:' + name
        finally:
            stop_requested.reset(token)


def bind_qq(hub, chat):
    path = chat.store.root / chat.cfg.id / 'qq-account.json'
    if not path.is_file() or not (chat.cfg.tools or {}).get('enabled', True):
        return
    try:
        adapter = QQAdapter(hub, path)
    except (OSError, KeyError, TypeError, ValueError):
        chat.mcp_services.report_adapter_error('qq', 'Invalid private QQ account configuration; connection not started.')
        return
    chat.mcp_services.register_adapter('qq', adapter)
