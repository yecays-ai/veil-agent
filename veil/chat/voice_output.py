"""Voice transport for MiniMax playback and SenseVoice transcription. Secrets are read locally and never logged or persisted."""
from dataclasses import dataclass
from decimal import Decimal
import json
import logging
import secrets
import ssl
import socket
import time
from urllib.request import Request, getproxies, urlopen
from urllib.error import HTTPError, URLError
import http.client
import os
from veil.core.runtime_env import env_file
import re
import urllib.error
import urllib.request
import uuid


MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_RESPONSE_BYTES = MAX_AUDIO_BYTES * 2 + 64 * 1024
REGION_HOSTS = {'cn': 'https://api.minimaxi.com', 'global': 'https://api.minimax.io'}
CJK = re.compile(r'[\u3400-\u9fff\U00020000-\U000323af]')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


DEFAULT_OPEN = urllib.request.build_opener(_NoRedirect()).open


@dataclass(frozen=True)
class VoiceConfig:
    api_key: str
    voice_id: str
    model: str
    region: str
    cny_per_10k_chars: Decimal


class VoiceError(Exception):
    def __init__(self, user_message, *, outcome_unknown=False):
        super().__init__(user_message)
        self.user_message = user_message
        self.outcome_unknown = outcome_unknown


def load_voice_config(root):
    """Return a complete valid local config, otherwise keep the feature hidden."""
    from dotenv import dotenv_values
    values = dotenv_values(env_file(root), interpolate=False, encoding='utf-8-sig')
    required = {name: str(values.get(name) or '').strip() for name in (
        'MINIMAX_API_KEY', 'MINIMAX_VOICE_ID', 'MINIMAX_MODEL', 'MINIMAX_REGION')}
    if not all(required.values()) or required['MINIMAX_REGION'].lower() not in REGION_HOSTS:
        return None
    try:
        rate = Decimal(str(values.get('MINIMAX_CNY_PER_10K_CHARS') or '3.5').strip())
        if not rate.is_finite() or rate <= 0:
            return None
    except Exception:
        return None
    return VoiceConfig(required['MINIMAX_API_KEY'], required['MINIMAX_VOICE_ID'],
                       required['MINIMAX_MODEL'], required['MINIMAX_REGION'].lower(), rate)


def billed_characters(text):
    return sum(2 if CJK.fullmatch(char) else 1 for char in text)


def _read_bounded(response):
    declared = response.headers.get('Content-Length')
    if declared:
        try:
            if int(declared) > MAX_RESPONSE_BYTES:
                raise VoiceError('MiniMax 返回的音频过大。')
        except ValueError:
            pass
    chunks, total = [], 0
    while True:
        chunk = response.read(min(64 * 1024, MAX_RESPONSE_BYTES + 1 - total))
        if not chunk:
            return b''.join(chunks)
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise VoiceError('MiniMax 返回的音频过大。')
        chunks.append(chunk)


class MiniMaxVoice:
    def __init__(self, config, store, budget, character, *, opener=DEFAULT_OPEN, root=None):
        self.root = root
        self.config, self.store, self.budget, self.character = config, store, budget, character
        self.opener = opener
        self.media_root = store.root / character / 'media'

    def _request(self, text, cfg):
        request = urllib.request.Request(
            REGION_HOSTS[cfg.region] + '/v1/t2a_v2', method='POST',
            headers={'Authorization': f'Bearer {cfg.api_key}', 'Content-Type': 'application/json'},
            data=json.dumps({
                'model': cfg.model, 'text': text, 'stream': False, 'output_format': 'hex',
                'voice_setting': {'voice_id': cfg.voice_id},
                'audio_setting': {'format': 'mp3', 'sample_rate': 32000,
                                  'bitrate': 128000, 'channel': 1},
            }).encode('utf-8'))
        try:
            with self.opener(request, timeout=60) as response:
                raw = _read_bounded(response)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise VoiceError('MiniMax 鉴权失败，请检查 API Key 和账号区域。') from exc
            if exc.code == 429:
                raise VoiceError('MiniMax 额度不足或请求过多。') from exc
            raise VoiceError(f'MiniMax 请求失败（HTTP {exc.code}）。') from exc
        except (TimeoutError, urllib.error.URLError, OSError, http.client.IncompleteRead) as exc:
            raise VoiceError('无法连接 MiniMax，请检查网络和账号区域。', outcome_unknown=True) from exc
        try:
            body = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeError) as exc:
            raise VoiceError('MiniMax 返回了无法读取的音频。') from exc
        code = (body.get('base_resp') or {}).get('status_code') if isinstance(body, dict) else None
        if type(code) is int and code != 0:
            if code == 1004:
                raise VoiceError('MiniMax 鉴权失败，请检查 API Key 和账号区域。')
            if code in (1002, 1039):
                raise VoiceError('MiniMax 额度不足或请求过多。')
            raise VoiceError(f'MiniMax 生成失败（错误码 {code}）。')
        value = (body.get('data') or {}).get('audio') if isinstance(body, dict) else None
        if (not isinstance(value, str) or not value or len(value) % 2
                or len(value) > MAX_AUDIO_BYTES * 2 or re.fullmatch(r'[0-9a-fA-F]+', value) is None):
            raise VoiceError('MiniMax 返回了无效音频。')
        audio = bytes.fromhex(value)
        if not audio or not (audio.startswith(b'ID3') or (len(audio) >= 2 and audio[0] == 0xff
                                                           and audio[1] & 0xe0 == 0xe0)):
            raise VoiceError('MiniMax 返回了无效 MP3。')
        return audio

    def synthesize(self, text):
        chars = billed_characters(text)
        cfg = load_voice_config(self.root) if self.root is not None else self.config
        if cfg is None:
            raise VoiceError('MiniMax 配置不完整，未发送。')
        amount = Decimal(chars) * cfg.cny_per_10k_chars / Decimal(10_000)
        reservation = self.budget.reserve_amount(
            self.character, cfg.model, amount, 'minimax-voice', billed_characters=chars)
        self.budget.mark_dispatched(reservation[0])
        try:
            audio = self._request(text, cfg)
        except VoiceError as exc:
            self.budget.settle_estimate(
                reservation, 'minimax-voice-failed',
                settled_amount=reservation[1] if exc.outcome_unknown else Decimal(0))
            raise
        except BaseException:
            self.budget.settle_upper_bound(reservation[0], accounting='minimax-voice-usage-unknown')
            raise
        self.budget.settle_estimate(reservation, 'minimax-voice', settled_amount=amount)
        media_id = uuid.uuid4().hex
        filename = media_id + '.mp3'
        try:
            self.media_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise VoiceError('语音已经生成，但无法保存到本机。') from exc
        target = self.media_root / filename
        temp = target.with_suffix('.tmp')
        try:
            try:
                with temp.open('wb', buffering=0) as handle:
                    if handle.write(audio) != len(audio):
                        raise OSError('short audio write')
                    handle.flush()
                    os.fsync(handle.fileno())
                temp.replace(target)
                if os.name != 'nt':
                    directory = os.open(self.media_root, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
            except OSError as exc:
                raise VoiceError('语音已经生成，但无法保存到本机。') from exc
        finally:
            temp.unlink(missing_ok=True)
        return {'id': media_id, 'filename': filename, 'path': f'media/{filename}',
                'mime': 'audio/mpeg', 'name': 'voice message'}

    def discard(self, media):
        try:
            (self.media_root / media['filename']).unlink(missing_ok=True)
        except (OSError, KeyError, TypeError):
            pass


logger = logging.getLogger(__name__)
SENSEVOICE_METADATA_TAG = re.compile(
    r'<\|(?:zh|en|yue|ja|ko|nospeech|HAPPY|SAD|ANGRY|NEUTRAL|FEARFUL|DISGUSTED|SURPRISED|'
    r'EMO_UNKNOWN|BGM|Speech|Applause|Laughter|Cry|Sneeze|Breath|Cough|Sing|Speech_Noise|'
    r'withitn|woitn|GBG|Event_UNK)\|>', re.IGNORECASE)
SENSEVOICE_EVENT_EMOJI = '🎼👏😀😭🤧😷'
SENSEVOICE_EMOTION_EMOJI = '😊😔😞😡😰🤢😮'
SENSEVOICE_EVENT_EMOJI_PREFIX = re.compile(rf'^(?:[{re.escape(SENSEVOICE_EVENT_EMOJI)}]\s*)+')
SENSEVOICE_EMOTION_EMOJI_SUFFIX = re.compile(rf'\s*[{re.escape(SENSEVOICE_EMOTION_EMOJI)}]+$')


VOICE_NO_SPEECH_ERROR = '没有识别到说话内容，可以重试识别。'


def clean_voice_transcript(text):
    """Remove SenseVoice rich emotion/event markers from dictation text."""
    text = SENSEVOICE_METADATA_TAG.sub('', text).strip()
    text = SENSEVOICE_EVENT_EMOJI_PREFIX.sub('', text)
    return SENSEVOICE_EMOTION_EMOJI_SUFFIX.sub('', text).strip()


VOICE_TRANSPORT_ERRORS = {
    'dns': '语音识别 DNS 解析失败（socket.gaierror），请检查本机网络或 DNS。',
    'tls_certificate': '语音识别 TLS 证书验证失败，请检查系统证书或 HTTPS 检查代理。',
    'tls': '语音识别 TLS 握手失败，请检查系统时间、证书或 HTTPS 代理。',
    'proxy': '语音识别代理连接失败，请检查代理设置。',
    'timeout': '语音识别请求超时，录音已保留；可以稍后重试。',
    'connection_refused': '语音识别连接被拒绝，请检查网络或代理。',
    'socket': '语音识别 socket 连接失败，请检查本机网络。',
    'transport': '语音识别传输失败，请查看 Agent 日志中的异常类型。',
}
def voice_transport_category(exc):
    """Classify urllib's wrapped transport exception without exposing credentials."""
    reason = exc.reason if isinstance(exc, URLError) else exc
    detail = str(reason).lower()
    if isinstance(reason, ssl.SSLCertVerificationError):
        return 'tls_certificate', reason
    if isinstance(reason, ssl.SSLError):
        return 'tls', reason
    if 'proxy' in detail or 'tunnel' in detail or (getproxies().get('https') and isinstance(reason, OSError)):
        return 'proxy', reason
    if isinstance(reason, socket.gaierror):
        return 'dns', reason
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return 'timeout', reason
    if isinstance(reason, ConnectionRefusedError) or getattr(reason, 'winerror', None) == 10061:
        return 'connection_refused', reason
    if isinstance(reason, OSError):
        return 'socket', reason
    return 'transport', reason


def transcribe_voice(config_root, raw, mime, name):
    from dotenv import dotenv_values
    key = (dotenv_values(env_file(config_root), interpolate=False, encoding='utf-8-sig')
           .get('EMBED_API_KEY') or '').strip()
    if not key:
        return None, '语音识别密钥未配置。'
    try:
        started = time.monotonic()
        boundary = '----veil-' + secrets.token_hex(12)
        body = bytearray()
        def field(label, value):
            body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="{label}"\r\n\r\n{value}\r\n'.encode())
        field('model', 'FunAudioLLM/SenseVoiceSmall')
        body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\nContent-Type: {mime}\r\n\r\n'.encode())
        body.extend(raw)
        body.extend(f'\r\n--{boundary}--\r\n'.encode())
        request = Request('https://api.siliconflow.cn/v1/audio/transcriptions', data=bytes(body),
                          headers={'Authorization': 'Bearer ' + key,
                                   'Content-Type': 'multipart/form-data; boundary=' + boundary})
        with urlopen(request, timeout=45) as response:
            trace_id = getattr(response, 'headers', {}).get('x-siliconcloud-trace-id', '')
            result = json.loads(response.read().decode('utf-8'))
        transcript = result.get("text") if isinstance(result, dict) else None
        if not isinstance(transcript, str):
            raise ValueError("invalid transcript")
        transcript = clean_voice_transcript(transcript)
        if not transcript:
            logger.info('SenseVoice found no speech: audio_bytes=%d', len(raw))
            return None, VOICE_NO_SPEECH_ERROR
        logger.info('SenseVoice transcription complete: elapsed_seconds=%.2f audio_bytes=%d trace_id=%s',
                    time.monotonic() - started, len(raw), trace_id or 'unavailable')
    except HTTPError as exc:
        logger.warning('SenseVoice HTTP failure: category=%s status=%s',
                       'proxy' if exc.code == 407 else 'http', exc.code)
        error = ('语音识别代理认证失败（HTTP 407），请检查代理设置。' if exc.code == 407 else
                 f'语音识别服务返回 HTTP {exc.code}，请检查密钥或服务权限。'
                 if exc.code in (401, 403) else f'语音识别服务返回 HTTP {exc.code}，请稍后重试。')
        return None, error
    except (URLError, TimeoutError, socket.timeout) as exc:
        category, reason = voice_transport_category(exc)
        logger.warning('SenseVoice transport failure: category=%s exception=%s errno=%s winerror=%s',
                       category, type(reason).__name__, getattr(reason, 'errno', None),
                       getattr(reason, 'winerror', None))
        error = VOICE_TRANSPORT_ERRORS[category]
        return None, error
    except (OSError, ValueError) as exc:
        logger.warning('SenseVoice response failure: exception=%s', type(exc).__name__)
        error = 'SenseVoice 返回内容无法解析或没有文字，录音已保留；可以重试识别。'
        return None, error
    return transcript, None
