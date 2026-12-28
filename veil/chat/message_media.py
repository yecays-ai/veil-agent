"""Project a role's saved attachments into model input and reduce old media when needed."""
import base64
import math
from functools import lru_cache
from pathlib import Path

from veil.chat.attachment_utils import (
    MAX_PHOTO_BYTES,
    MEDIA_ID_PATTERN,
    MEDIA_TYPES,
    project_media,
    voice_recording,
)
from veil.core.agent_types import UserError, identity_text
from veil.core.model_request import messages_have_images


def compact_media(media):
    compact = {k: media[k] for k in ('id', 'filename', 'mime', 'name', 'kind', 'transcript') if isinstance(media.get(k), str)}
    if media.get('kind') in ('file', 'video') and type(media.get('tokens')) is int:
        compact['tokens'] = media['tokens']
    if media.get('album'):
        compact['album'] = [compact_media(pic) for pic in media['album']]
    if isinstance(d := media.get('duration'), (int, float)) and not isinstance(d, bool) and math.isfinite(float(d)) and 0 < float(d) <= 1200:
        compact['duration'] = int(d) if float(d).is_integer() else round(float(d), 1)
    return compact


def _read_photo(path, mime, size, _mtime_ns):
    if size > MAX_PHOTO_BYTES:
        raise UserError('图片文件超过 5 MB，未发送。')
    if not size:
        raise UserError('图片文件为空，已停止；请保留 data 文件夹。')
    with path.open('rb') as handle:
        raw = handle.read(MAX_PHOTO_BYTES + 1)
    if not 1 <= len(raw) <= MAX_PHOTO_BYTES:
        raise UserError('图片文件超过 5 MB，未发送。' if len(raw) > MAX_PHOTO_BYTES else '图片文件为空，已停止；请保留 data 文件夹。')
    return f'data:{mime};base64,{base64.b64encode(raw).decode("ascii")}'


class MessageMedia:
    def __init__(self, directory):
        self.directory = directory
        # Keep cached image bytes local to this conversation, keyed by file size and mtime.
        self._cached_photo = lru_cache(maxsize=32)(_read_photo)

    def content(self, text, media, *, historical=False, voice_info=None):
        if not isinstance(media, dict):
            return text
        if media.get('album'):
            first = {k: v for k, v in media.items() if k != 'album'}
            return self.content(text, first, historical=historical, voice_info=voice_info) + [
                part for pic in media['album'] for part in self.content('', pic, historical=historical, voice_info=voice_info)
                if isinstance(part, dict) and part.get('type') in ('image_url', 'media_reference')
            ]
        if media.get('kind') == 'voice':
            return self._voice(text, media, historical, voice_info)
        if media.get('kind') in ('file', 'video'):
            return _document(text, media, historical)
        filename, mime = media.get('filename'), media.get('mime')
        if not (isinstance(filename, str) and Path(filename).name == filename
                and isinstance(mime, str) and mime.startswith('image/') and mime in MEDIA_TYPES):
            raise UserError('图片记录无效，已停止；请保留 data 文件夹。')
        path = self.directory / filename
        try:
            stat = path.stat()
            mtime = getattr(stat, 'st_mtime_ns', None)
            read = self._cached_photo if mtime is not None else _read_photo
            url = read(path, mime, stat.st_size, mtime)
        except OSError as exc:
            raise UserError('图片文件无法读取，已停止；请保留 data 文件夹。') from exc
        return [{'type': 'text', 'text': 'What do you see in this photo?' if text == '[图片]' else text},
                {'type': 'image_url', 'image_url': {'url': url}, **({'historical': True} if historical else {})}]

    def _voice(self, text, media, historical, voice_info):
        body, secs = str(text or '').removeprefix('[voice message]').lstrip(), compact_media(media).get('duration')
        prefix = f'[voice message, {secs:g}s]' if secs is not None else '[voice message]'
        if voice_info and not body:
            body = (voice_info(media.get('id')) or {}).get('transcript')
        body = body or media.get('transcript') or ''
        label = f'{prefix} {body}' if body else prefix
        if media.get('mime') == 'audio/wav':
            try:
                recording = voice_recording(self.directory, media)
            except UserError:
                if not body:
                    raise
            else:
                return [{'type': 'text', 'text': label}, {**recording, 'transcribed': bool(body), 'historical': historical}]
        if body and not historical:
            return [{'type': 'text', 'text': label, 'voice_id': media['id']}]
        return label


def _document(text, media, historical):
    mid, mime = media.get('id'), media.get('mime')
    suffix = MEDIA_TYPES.get(mime, (None, None))[0]
    if not isinstance(mid, str) or not MEDIA_ID_PATTERN.fullmatch(mid) or not suffix or media.get('filename') != mid + suffix:
        raise UserError('附件记录无效，已停止；请保留 data 文件夹。')
    tokens = media.get('tokens')
    if type(tokens) is not int or tokens <= 0:
        tokens = 4096
    label = '[视频]' if media['kind'] == 'video' else '[PDF]'
    return [{'type': 'text', 'text': text or label},
            {'type': 'media_reference', 'id': mid, 'mime': mime, 'name': media.get('name') or ('video' + suffix),
             'tokens': tokens, 'historical': historical}]


def degrade_oldest_media(history, cfg):
    placeholder = identity_text('[{user_name} sent a photo]', cfg)
    for msg in history:
        parts = msg.get('content')
        if isinstance(parts, list) and any(isinstance(x, dict) and x.get('type') == 'media_reference' for x in parts):
            msg['content'] = project_media([msg], audio=False, files=False, video=False)[0]['content']
            return True
        if not messages_have_images((msg,)):
            continue
        lines = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if part.get('type') == 'image_url':
                lines.append(placeholder)
            elif part.get('type') == 'text':
                text = str(part.get('text') or '').strip()
                if text and text != 'What do you see in this photo?':
                    lines.append(text)
        msg['content'] = '\n'.join(lines) or placeholder
        return True
    return False
