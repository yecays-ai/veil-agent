"""Chat, approvals, media and interactive content served to desktop and phone."""

import base64
import json
import re
import time
from urllib.parse import unquote

import anyio
from starlette.responses import FileResponse

from veil.autonomy import phone_push
from veil.chat.attachment_utils import (
    MAX_ATTACHMENT_BYTES,
    MAX_PHOTO_BYTES,
    MAX_VOICE_UPLOAD_BYTES,
    MEDIA_ID_PATTERN,
    VOICE_MIME,
)
from veil.chat.stickers import StickerError, parse_sticker_text
from veil.core.agent_types import UserError, whisper_payload
from veil.core.model_settings import SettingsError
from veil.phone_activity import activity_revision
from veil.server import chat_timeline
from veil.server.chat_translation import translate_bubble
from veil.server.http_transport import (
    MAX_GENERATED_VOICE_BYTES,
    MAX_MEDIA_BYTES,
    SECURITY_HEADERS,
    http_response,
)


class ChatRoutes:
    def _get_events(self, query):
        try:
            after = max(0, int((query.get('after') or ['0'])[0]))
        except ValueError:
            after = 0
        if (view := self.headers.get('X-Veil-Phone-View')) and self.chat_device() == 'phone':
            phone_push.record_phone_view(self.hub, view, after)
        compact = query.get('compact') == ['1']
        if after == 0 and not compact:
            self.hub.models_reload_pending = True
        if self.hub.models_reload_pending and not self.hub.chat_occupied:
            models = getattr(getattr(self.hub.chat, 'cfg', None), 'models', None)
            env_lock = getattr(models, 'env_lock', None)
            lock = getattr(models, 'lock', None)
            if env_lock is None or env_lock.acquire(blocking=False):
                try:
                    if lock is None or lock.acquire(blocking=False):
                        try:
                            self.hub.refresh_models(reload=True)
                            self.hub.models_reload_pending = False
                        except SettingsError:
                            self.hub.models_reload_pending = False
                        finally:
                            if lock is not None:
                                lock.release()
                finally:
                    if env_lock is not None:
                        env_lock.release()
        context = (query.get('context') or ['full'])[0]
        snapshot = self.hub.snapshot(after, compact=compact, context=context)
        from veil.chat.chat_appearance import current
        snapshot['chat_appearance'] = current(self.hub.chat)
        chat = self.hub.chat
        if chat and getattr(chat, 'store', None):
            if records := getattr(chat, 'life_records', None):
                snapshot['life_revision'] = records.revision + chat.long_tasks.revision
            snapshot['ledger_revision'] = getattr(chat, 'ledger_revision', 0)
            snapshot['footprint_revision'] = activity_revision(chat.store.root / chat.cfg.id)
            try:
                with (chat.store.root / chat.cfg.id / 'workspace/mcp-local/.pet-action.json').open(encoding='utf-8') as stream:
                    pet = json.loads(stream.read(256))
                if (isinstance(pet, dict) and isinstance(pet.get('action'), str)
                        and re.fullmatch(r'[a-z]{1,16}', pet['action'])
                        and type(pet.get('at')) in (int, float) and 0 <= time.time() - pet['at'] <= 15):
                    snapshot['pet_action'] = {'action': pet['action'], 'at': pet['at']}
            except (OSError, ValueError):
                pass
        return http_response(200, snapshot)

    def _post_send(self, body):
        text, request_id = body.get('text'), body.get('request_id')
        if not isinstance(text, str) or not text.strip():
            return http_response(400, {'error': 'empty'})
        if not isinstance(request_id, str) or not 0 < len(request_id) <= 100:
            return http_response(400, {'error': 'request_id'})
        supplied_media = body.get('media')
        if supplied_media is not None and (not isinstance(supplied_media, dict) or supplied_media.get('id') is None):
            return http_response(400, {'error': 'invalid media'})
        media_id = supplied_media['id'] if supplied_media is not None else None
        text = text.strip()
        if (card := whisper_payload(text)) and card['secret'] is None:
            return http_response(400, {'error': 'whisper', 'message': '悄悄话格式无效，未发送。'})
        source = self.chat_device()
        if (source == 'desktop' and self.headers.get('X-Veil-Voice-Wake') == '1'
                and isinstance(media_id, str)
                and (self.hub.media.info(media_id) or {}).get('kind') == 'voice'):
            source = 'voice_wake'
        after_media = body.get('after_media')
        if after_media is not None and not chat_timeline._valid_id(after_media):
            return http_response(400, {'error': 'after_media'})
        reply_to = body.get('reply_to')
        if reply_to is not None and not chat_timeline._valid_id(reply_to):
            return http_response(400, {'error': 'reply_to'})
        result, message = self.hub.submit(text, request_id, media_id, source=source, after_media=after_media, reply_to=reply_to,
                                          sticker_id=body.get('sticker_id'))
        if result == 'sticker':
            return http_response(409, {'error': 'sticker', 'message': '表情图片已失效，请重新选择。'})
        if result == 'request_id':
            return http_response(400, {'error': result})
        if result == 'blocked':
            return http_response(200, {'ok': True, 'delivery_rejected': 'blocked'})
        if result in ('accepted', 'duplicate'):
            if result == 'accepted' and text == '/quit':
                self.hub.push('notice', '正在保存并退出，稍等几秒，然后可以关掉这个页面。')
            return http_response(200, {'ok': True, 'duplicate': result == 'duplicate'})
        if isinstance(media_id, str) and request_id == 'voice-send-' + media_id:
            try:
                self.hub.discard_voice(media_id)
            except (OSError, UserError):
                self.hub.push('error', chat_timeline.MEDIA_WARNING)
        if result == 'quote':
            return http_response(409, {'error': 'quote', 'message': '引用已失效，请取消引用后重试。'})
        if result == 'media_missing':
            return http_response(400, {'error': 'invalid media', 'code': 'media_missing',
                                       'message': '附件暂存已失效，请重新发送。'})
        if result in ('media', 'media_command'):
            return http_response(400, {'error': 'invalid media' if result == 'media' else 'media cannot be sent with a command'})
        storage = result in ('storage', 'media_storage')
        response = {'error': result, **({'message': message} if storage else {})}
        return http_response(500 if storage else 409, response)

    def _post_voice_retry(self, body):
        media_id = body.get('media_id')
        if not isinstance(media_id, str) or not MEDIA_ID_PATTERN.fullmatch(media_id):
            return http_response(400, {'error': 'invalid voice'})
        if (self.hub.media.info(media_id) or {}).get('kind') != 'voice':
            return http_response(404, {'error': 'invalid voice'})
        transcript, error = self.hub.retry_voice_transcription(media_id)
        if not (media := self.hub.media.info(media_id)):
            return http_response(404, {'error': 'invalid voice'})
        status_media = {**media, 'transcription_error': error} if error and not media.get('transcription_error') else media
        self.hub.push('voice_status', '', media=status_media)
        return http_response(200, {'ok': True, 'media': status_media, 'transcript': transcript, 'transcription_error': error})

    def _post_composing(self, body):
        if not isinstance(body.get('composing'), bool):
            return http_response(400, {'error': 'composing'})
        raw_client_id = body.get('client_id')
        client_id = raw_client_id.strip()[:128] if isinstance(raw_client_id, str) and raw_client_id.strip() else None
        raw_seq = body.get('seq')
        seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
        if self.hub.input_coordinator.set_composing(
                body['composing'], client_id=client_id, seq=seq, source=self.chat_device(),
                activity=body.get('activity') is not False, sent=body.get('sent') is True):
            return http_response(200, {'ok': True})
        return http_response(409, {'error': 'stopping'})

    def _post_request_reply(self, _body):
        if self.hub.request_reply():
            return http_response(202, {'ok': True})
        else:
            return http_response(409, {'error': 'stopping'})

    def _post_stop(self, body):
        scope = body.get('scope')
        if scope not in (None, 'reply', 'all'):
            return http_response(400, {'error': 'invalid stop scope'})
        try:
            stopped = self.hub.stop_turn(scope)
        except (OSError, UserError):
            return http_response(503, {'error': '未能确认停止结果，请检查任务状态。'})
        return http_response(200, {'ok': True}) if stopped else http_response(409, {'error': 'not replying'})

    def _get_pending_approvals(self):
        try:
            return http_response(200, self.hub.pending_approvals())
        except UserError as exc:
            return http_response(400, {'error': str(exc)})

    def _post_pending_approvals(self, body):
        try:
            return http_response(200, {'ok': True, 'item': self.hub.decide_pending(body)})
        except UserError as exc:
            return http_response(409 if '已经' in str(exc) or '不在了' in str(exc) else 400, {'error': str(exc)})

    def _phone_screen_share(self, body=None):
        if self.chat_device() != 'phone':
            return http_response(403, {'error': 'phone share only'})
        hub = self.hub
        if not hub.chat or hub.stopping or hub.stopped:
            return http_response(503, {'error': 'chat unavailable'})
        try:
            with hub.cond:
                current = hub.chat.pending_approvals.screen_share_request()
                if body is None:
                    return http_response(200, {'request_id': current['id'] if current else '',
                                               'prompt': current['prompt'] if current else ''})
                if not current or body.get('request_id') != current['id']:
                    return http_response(409, {'error': '截图申请已处理或过期'})
                if set(body) != {'request_id', 'data'} or not isinstance(body['data'], str):
                    raise ValueError
                raw = base64.b64decode(body['data'].replace('\r', '').replace('\n', ''), validate=True)
                if not 0 < len(raw) <= MAX_PHOTO_BYTES:
                    raise ValueError
                request_id = 'phone-screen-' + current['id']
                # A crash after chat admission must not send a second image for the same request.
                saved = hub._saved_user_row(request_id)
                if saved and (saved.get('delivery_rejected') or not saved.get('media')):
                    return http_response(409, {'error': '原截图未送达，请发起新申请'})
                if not saved and request_id not in hub.input_coordinator.submissions:
                    media = hub.media.save_media('image/jpeg', raw, 'phone-screen.jpg')
                    if not media:
                        raise ValueError
                    result, _ = hub.submit('我主动分享的图片（回应手机截图申请）', request_id, media['id'], source='phone')
                    if result not in ('accepted', 'duplicate'):
                        return http_response(409, {'error': '截图未确认送达，请查看聊天记录'})
                hub.decide_pending({'id': current['id'], 'decision': 'approved'}, shared_screen=True)
                return http_response(200, {'ok': True})
        except (ValueError, TypeError, base64.binascii.Error):
            return http_response(400, {'error': '请选择一张不超过 5 MB 的 JPEG 图片'})
        except (OSError, UserError):
            return http_response(503, {'error': '此次截图分享结果未确认，请查看聊天记录'})

    def _post_approve(self, body):
        answer = body.get('answer')
        if answer not in ('y', 'n'):
            return http_response(400, {'error': 'answer'})
        elif not self.hub.answer(body.get('id'), answer):
            return http_response(409, {'error': 'no such pending approval'})
        else:
            return http_response(200, {'ok': True})

    def _post_work_checkpoint(self, body):
        checkpoint = getattr(self.hub.chat, 'investigation', None)
        checkpoint_id = body.get('id')
        if checkpoint is None:
            return http_response(409, {'error': 'unavailable'})
        elif body.get('action') != 'close' or not isinstance(checkpoint_id, str) or not checkpoint_id:
            return http_response(400, {'error': 'action'})
        else:
            try:
                checkpoint.close_work(checkpoint_id)
                return http_response(200, {'ok': True, 'work_checkpoint': checkpoint.work_view()})
            except UserError as exc:
                return http_response(409, {'error': str(exc)})
            except OSError as exc:
                return http_response(500, {'error': str(exc)})

    def _get_chat_archive(self, query):
        chat = self.hub.chat
        if chat is None:
            return http_response(503, {'error': '聊天记录还没准备好。'})
        elif self.request.url.path.endswith('/search'):
            media = self.hub.media
            return http_response(*chat_timeline.archive_search(chat, query, media.attachment_info, voice_revision=media.voice_revision))
        else:
            return http_response(*chat_timeline.archive_together(chat))

    def _post_chat_archive(self, body):
        if self.hub.chat is None:
            return http_response(503, {'error': '聊天记录还没准备好。'})
        status, result = chat_timeline.archive_together(self.hub.chat, body)
        if status == 200:
            self.hub.push('together_updated', '')
        return http_response(status, result)

    def _post_translate(self, body):
        return http_response(*translate_bubble(body.get('text'), self.hub.chat, body.get('revision')))

    def _post_message_action(self, body):
        return http_response(*chat_timeline.post_message_action(self.hub, body))

    def _get_attachment(self, query):
        media_ids = query.get('id', [])
        if len(query) != 1 or len(media_ids) != 1 or not MEDIA_ID_PATTERN.fullmatch(media_ids[0]):
            return http_response(400, {'error': 'invalid attachment'})
        saved = self.hub.media.read_attachment(media_ids[0])
        if not saved:
            return http_response(404, {'error': 'attachment not found'})
        media, raw = saved
        if self.request.url.path == '/api/attachment':
            return http_response(200, {'attachment': media})
        elif media.get('view') != 'text':
            return http_response(415, {'error': 'attachment is not plain text'})
        else:
            try:
                return http_response(200, {'text': raw.decode('utf-8')})
            except UnicodeDecodeError:
                return http_response(415, {'error': 'attachment is not UTF-8 text'})

    def _get_media(self, url, query):
        if denied := self._denial((query.get('t') or [''])[0]):
            return denied
        media_id = url.path.rsplit('/', 1)[-1].split('.', 1)[0]
        media = self.hub.media.info(media_id)
        if not media:
            return http_response(404, {'error': 'not found'})
        try:
            path = self.hub.media.root / media['filename']
            if media.get('kind') == 'attachment':
                saved = self.hub.media.read_attachment(media_id)
                if not saved:
                    raise OSError('attachment unavailable')
                _, attachment_data = saved
                size = len(attachment_data)
            elif media.get('kind') == 'voice' and (media.get('delivery_pending') or media.get('request_id') == 'voice-' + media_id):
                # Windows cannot unlink an open draft if sending fails during audio preload.
                with self.hub.media.lock, path.open('rb') as recording:
                    attachment_data = recording.read(MAX_VOICE_UPLOAD_BYTES + 1)
                size = len(attachment_data)
            else:
                attachment_data = None
            limit = (MAX_GENERATED_VOICE_BYTES if media.get('mime') == VOICE_MIME else
                     (MAX_VOICE_UPLOAD_BYTES if media.get('kind') == 'voice' else
                      (MAX_ATTACHMENT_BYTES if media.get('kind') == 'attachment' else MAX_MEDIA_BYTES)))
            if attachment_data is None:
                stat_result = path.stat()
                if not path.is_file() or stat_result.st_size > limit:
                    raise OSError('media unavailable')
                return FileResponse(path, media_type=media['mime'], stat_result=stat_result, headers=SECURITY_HEADERS)
            if size > limit:
                raise OSError('media too large')
            status = 200
            start, end = 0, size - 1
            range_header = self.headers.get('Range', '')
            range_match = (re.fullmatch(r'bytes=(\d*)-(\d*)', range_header.strip())
                           if len(range_header) <= 128 else None)
            if range_match:
                first, last = range_match.groups()
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                elif last:
                    suffix_length = int(last)
                    start = max(0, size - suffix_length)
                    end = size - 1
                if start >= size or start > end or end < 0 or not first and not last:
                    return http_response(416, b'', media['mime'], {
                        'Accept-Ranges': 'bytes', 'Content-Range': f'bytes */{size}'})
                end = min(end, size - 1)
                status = 206
            length = max(0, end - start + 1)
            data = attachment_data[start:start + length]
        except OSError:
            return http_response(404, {'error': 'not found'})
        else:
            headers = {'Accept-Ranges': 'bytes'}
            content_type = media['mime']
            if media.get('kind') == 'attachment':
                if media.get('view') == 'html':
                    content_type = 'application/octet-stream'
                    headers['Content-Disposition'] = f'attachment; filename="{media["filename"]}"'
                elif media.get('view') == 'text':
                    content_type = 'text/plain; charset=utf-8'
            if status == 206:
                headers['Content-Range'] = f'bytes {start}-{end}/{size}'
            return http_response(status, data, content_type, headers)

    def _post_upload(self, body, *, voice=False):
        kind = 'voice' if voice else 'image'
        try:
            mime, encoded = body.get('mime'), body.get('data')
            if not isinstance(mime, str) or not isinstance(encoded, str):
                raise ValueError
            raw = base64.b64decode(encoded, validate=True)
            name = body.get('name', kind)
            if voice:
                media = self.hub.media.save_voice(mime, raw, name, duration=body.get('duration'))
            else:
                upload_id = body.get('upload_id')
                if upload_id is not None and (not isinstance(upload_id, str) or not re.fullmatch(r'[a-f0-9]{32}', upload_id)):
                    raise ValueError
                media = self.hub.media.save_media(mime, raw, name, **({'upload_id': upload_id} if upload_id else {}))
            if not media:
                raise ValueError
        except (ValueError, TypeError, base64.binascii.Error):
            return http_response(400, {'error': f'invalid {kind}'})
        except OSError:
            return http_response(500, {'error': f'{kind} storage failed'})
        if not voice:
            return http_response(201, {'ok': True, 'media': media})
        if body.get('send_first') is True:
            if self.headers.get('X-Veil-Voice-Wake') != '1' or self.chat_device() != 'desktop':
                self.hub.media.start_voice_transcription(self.hub.config_root, media['id'], self.hub.voice_transcribed)
            media = self.hub.media.info(media['id'])
            return http_response(202, {'ok': True, 'media': media})
        else:
            transcript, error = self.hub.retry_voice_transcription(media['id'])
            media = self.hub.media.info(media['id'])
            return http_response(200, {'ok': True, 'media': media, 'transcript': transcript,
                             'transcription_error': error})

    def _get_stickers(self, _query):
        library = self.hub.sticker_library
        if library is None:
            return http_response(503, {'error': '表情包暂不可用。'})
        try:
            return http_response(200, library.snapshot())
        except ValueError as exc:
            return http_response(500, {'error': str(exc)})

    def _get_sticker_file(self, url, query):
        if denied := self._denial((query.get('t') or [''])[0]):
            return denied
        read = self.hub.sticker_library.read_file(url.path.rsplit('/', 1)[-1]) if self.hub.sticker_library else None
        if not read:
            return http_response(404, {'error': 'not found'})
        data, mime = read
        headers = {}
        if mime == 'image/svg+xml':
            headers['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:"
        return http_response(200, data, mime, headers)

    def _post_stickers(self, body):
        library = self.hub.sticker_library
        if library is None:
            return http_response(503, {'error': '表情包暂不可用。'})
        action = body.get('action')
        try:
            if action == 'add_pack':
                pack = library.add_pack(body.get('name'))
                result = {'pack': {'id': pack['id'], 'name': pack['name']}}
            elif action == 'move_pack':
                library.move_pack(body.get('id'), body.get('target_id'))
                result = {}
            elif action == 'rename_pack':
                library.rename_pack(body.get('id'), body.get('name'))
                result = {}
            elif action == 'delete_pack':
                library.delete_pack(body.get('id'))
                result = {}
            elif action == 'parse':
                rows, skipped = parse_sticker_text(body.get('text') if isinstance(body.get('text'), str) else '')
                return http_response(200, {'ok': True, 'rows': rows, 'skipped': skipped})
            elif action == 'add_links':
                rows = body.get('rows')
                if not isinstance(rows, list):
                    raise StickerError('没有可添加的链接。')
                added, failed = library.add_links(body.get('pack'), rows)
                result = {'added': added, 'failed': failed}
            elif action == 'rename':
                result = {'name': library.rename_sticker(body.get('id'), body.get('name'))}
            elif action == 'delete':
                library.delete_sticker(body.get('id'))
                result = {}
            else:
                return http_response(400, {'error': 'bad request'})
        except StickerError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError:
            return http_response(500, {'error': '表情包没能保存到本机。'})
        return http_response(200, {'ok': True, **result, **library.snapshot()})

    def _post_sticker_upload(self, body):
        library = self.hub.sticker_library
        try:
            if library is None:
                raise ValueError
            raw = base64.b64decode(body['data'], validate=True)
            name, pack = body.get('name'), body.get('pack')
            if not isinstance(name, str) or not isinstance(pack, str):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return http_response(400, {'error': 'bad request'})
        try:
            library.add_bytes(pack, name, raw)
        except StickerError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError:
            return http_response(500, {'error': '表情包没能保存到本机。'})
        return http_response(200, {'ok': True, **library.snapshot()})

    def _get_screen_pop_next(self, query):
        if query:
            return http_response(400, {'error': 'query'})
        else:
            return http_response(200, {'commands': self.hub.screen_pop.pending()})

    def _post_screen_pop(self, body):
        if self.request.url.path == '/api/screen-pop/claim':
            if set(body) != {'id'} or not isinstance(body.get('id'), str):
                return http_response(400, {'error': 'invalid screen-pop id'})
            command = self.hub.screen_pop.claim(body['id'])
            if command is None:
                return http_response(409, {'error': 'screen-pop is no longer pending'})
            else:
                return http_response(200, {'command': command})
        event = body.get('event')
        expected = ({'id', 'event', 'style', 'total'} if event == 'shown'
                    else {'id', 'event', 'item'})
        if set(body) != expected:
            return http_response(409, {'error': 'screen-pop event was rejected'})
        try:
            accepted = self.hub.record_screen_pop_event(body)
        except (OSError, UserError):
            return http_response(500, {'error': 'screen-pop event could not be saved'})
        return http_response(200 if accepted else 409,
                   {'ok': True} if accepted else {'error': 'screen-pop event was rejected'})

    def _get_game(self, raw_path):
        parts = raw_path.split('/', 3)
        if len(parts) != 4:
            return http_response(404, {'error': 'game resource unavailable'})
        if denied := self._game_origin_denial():
            return denied
        try:
            parts[3] = unquote(parts[3], errors='strict')
        except UnicodeError:
            return http_response(404, {'error': 'game resource unavailable'})
        manager = getattr(self.hub, 'game_manager', None)
        if manager is None:
            return http_response(404, {'error': 'game unavailable'})
        try:
            if parts[3] == 'veil-score.js':
                from veil.life.lab_games import score_helper
                _folder, _entry, game_id = manager._entry(parts[2])
                body = score_helper(parts[2], game_id).encode('utf-8')
                mime = 'text/javascript; charset=utf-8'
            else:
                body, mime = manager.resource(parts[2], parts[3])
        except (OSError, ValueError):
            return http_response(404, {'error': 'game resource unavailable'})
        from veil.life.lab_preview import _csp
        return http_response(200, body, mime, {
            'Content-Security-Policy': _csp(),
            'Cross-Origin-Resource-Policy': 'same-origin'})

    async def _handle_game_score(self, url):
        parts = url.path.split('/')
        if len(parts) != 4 or parts[3] != 'score':
            return http_response(404, {'error': 'game endpoint unavailable'})
        if denied := self._game_origin_denial(post=True):
            return denied
        manager = getattr(self.hub, 'game_manager', None)
        if manager is None:
            return http_response(404, {'error': 'game unavailable'})
        try:
            if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
                raise ValueError('JSON is required.')
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= 2048:
                raise ValueError('Score body exceeds the limit.')
            raw_body = await self._read_body_async(2048)
        except ValueError as exc:
            return http_response(400, {'error': str(exc)})
        try:
            result = await anyio.to_thread.run_sync(manager.save, parts[2], raw_body)
        except ValueError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError:
            return http_response(500, {'error': 'Score could not be saved.'})
        else:
            return http_response(200, result)
