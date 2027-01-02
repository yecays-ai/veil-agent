"""Voice transport for MiniMax playback and SenseVoice transcription."""
import http.client
import io
import json
import logging
import re
import secrets
import socket
import ssl
import time
import urllib.request
import uuid
from dataclasses import dataclass
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.request import Request, getproxies, urlopen

from veil.core.agent_types import UserError
from veil.core.runtime_env import env_file
from veil.core.url_requests import NoRedirect, url_request_not_sent
from veil.paths import atomic_write_bytes

MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_RESPONSE_BYTES = MAX_AUDIO_BYTES * 2 + 64 * 1024
VOICE_ID_FILE = 'voice-id.txt'
REGION_HOSTS = {'cn': 'https://api.minimaxi.com', 'global': 'https://api.minimax.io'}
CJK = re.compile(r'[\u3400-\u9fff\U00020000-\U000323af]')
logger = logging.getLogger(__name__)


DEFAULT_OPEN = urllib.request.build_opener(NoRedirect()).open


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
        self.user_message, self.outcome_unknown = user_message, outcome_unknown


def load_voice_config(root, *, voice_id=None, model=None):
    from dotenv import dotenv_values
    values = dotenv_values(env_file(root), interpolate=False, encoding='utf-8-sig')
    api_key = str(values.get('MINIMAX_API_KEY') or '').strip()
    region = str(values.get('MINIMAX_REGION') or '').strip().lower()
    chosen_voice = str(voice_id or '').strip()
    chosen_model = (str(model).strip() if isinstance(model, str) else '') or str(values.get('MINIMAX_MODEL') or '').strip()
    if not all((api_key, chosen_voice, chosen_model)) or region not in REGION_HOSTS:
        return None
    try:
        rate = Decimal(str(values.get('MINIMAX_CNY_PER_10K_CHARS') or '3.5').strip())
        if not rate.is_finite() or rate <= 0:
            return None
    except Exception:
        return None
    return VoiceConfig(api_key, chosen_voice, chosen_model, region, rate)


def read_voice_id(path):
    try:
        return path.read_text(encoding='utf-8-sig').strip()
    except FileNotFoundError:
        return ''


def migrate_voice_id(root, path):
    """Retire the old Peter-only key after the local role file is verified."""
    from dotenv.parser import parse_stream

    env = env_file(root)
    try:
        stat = env.stat()
        original = env.read_bytes()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise UserError('无法读取旧音色配置，未启动。') from exc
    try:
        raw = original.decode('utf-8-sig')
        bindings = list(parse_stream(io.StringIO(raw)))
        key = 'MINIMAX_VOICE_ID'
        old_values = [b.value for b in bindings if b.key == key]
        if not old_values:
            return
        old = str(old_values[-1] or '').strip()
        if old:
            if not path.exists():
                atomic_write_bytes(path, (old + '\n').encode('utf-8'), replace=False)
            if read_voice_id(path) != old:
                raise UserError('Peter 的新旧音色不同，请核对角色音色文件后再迁移。')
        cleaned = ''.join(b.original.string for b in bindings if b.key != key)
        bom = b'\xef\xbb\xbf' if original.startswith(b'\xef\xbb\xbf') else b''
        atomic_write_bytes(env, bom + cleaned.encode('utf-8'), expected=stat)
    except (OSError, UnicodeError) as exc:
        raise UserError('Peter 的旧音色迁移未完成，未启动；请检查本地文件。') from exc


def billed_characters(text):
    return sum(2 if CJK.fullmatch(ch) else 1 for ch in text)


def _read_bounded(response):
    try:
        if (declared := response.headers.get('Content-Length')) and int(declared) > MAX_RESPONSE_BYTES:
            raise VoiceError('MiniMax 返回的音频过大。', outcome_unknown=True)
    except ValueError:
        pass
    chunks, total = [], 0
    while chunk := response.read(min(65536, MAX_RESPONSE_BYTES + 1 - total)):
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise VoiceError('MiniMax 返回的音频过大。', outcome_unknown=True)
        chunks.append(chunk)
    return b''.join(chunks)


class MiniMaxVoice:
    def __init__(self, config, store, budget, character, *, opener=DEFAULT_OPEN, root=None,
                 model=None):
        self.root, self.config, self.store, self.budget, self.character, self.opener = root, config, store, budget, character, opener
        self.model = model
        self.media_root = store.root / character / 'media'

    def _request(self, text, cfg):
        req = Request(
            REGION_HOSTS[cfg.region] + '/v1/t2a_v2', method='POST',
            headers={'Authorization': f'Bearer {cfg.api_key}', 'Content-Type': 'application/json'},
            data=json.dumps({
                'model': cfg.model, 'text': text, 'stream': False, 'output_format': 'hex',
                'voice_setting': {'voice_id': cfg.voice_id},
                'audio_setting': {'format': 'mp3', 'sample_rate': 32000, 'bitrate': 128000, 'channel': 1},
            }).encode('utf-8'))
        try:
            with self.opener(req, timeout=60) as resp:
                raw = _read_bounded(resp)
        except HTTPError as exc:
            msg = ('MiniMax 鉴权失败，请检查 API Key 和账号区域。' if exc.code in (401, 403) else
                   'MiniMax 额度不足或请求过多。' if exc.code == 429 else f'MiniMax 请求失败（HTTP {exc.code}）。')
            raise VoiceError(msg, outcome_unknown=exc.code >= 500 or exc.code == 408) from exc
        except (TimeoutError, URLError, OSError, http.client.IncompleteRead) as exc:
            raise VoiceError('无法连接 MiniMax，请检查网络和账号区域。', outcome_unknown=True) from exc
        try:
            body = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeError) as exc:
            raise VoiceError('MiniMax 返回了无法读取的音频。', outcome_unknown=True) from exc
        code = (body.get('base_resp') or {}).get('status_code') if isinstance(body, dict) else None
        if type(code) is int and code != 0:
            raise VoiceError('MiniMax 鉴权失败，请检查 API Key 和账号区域。' if code == 1004 else
                             'MiniMax 额度不足或请求过多。' if code in (1002, 1039) else f'MiniMax 生成失败（错误码 {code}）。')
        value = (body.get('data') or {}).get('audio') if isinstance(body, dict) else None
        if not isinstance(value, str) or not value or len(value) % 2 or len(value) > MAX_AUDIO_BYTES * 2 or not re.fullmatch(r'[0-9a-fA-F]+', value):
            raise VoiceError('MiniMax 返回了无效音频。', outcome_unknown=True)
        audio = bytes.fromhex(value)
        if not audio or not (audio.startswith(b'ID3') or (len(audio) >= 2 and audio[0] == 0xff and audio[1] & 0xe0 == 0xe0)):
            raise VoiceError('MiniMax 返回了无效 MP3。', outcome_unknown=True)
        return audio

    def synthesize(self, text):
        chars = billed_characters(text)
        cfg = (load_voice_config(self.root, voice_id=read_voice_id(self.store.root / self.character / VOICE_ID_FILE),
                                 model=self.model) if self.root is not None else self.config)
        if cfg is None:
            raise VoiceError('MiniMax 配置不完整，未发送。')
        amount = Decimal(chars) * cfg.cny_per_10k_chars / Decimal(10_000)
        res = self.budget.reserve_amount(self.character, cfg.model, amount, 'minimax-voice', billed_characters=chars)
        self.budget.mark_dispatched(res[0])
        try:
            audio = self._request(text, cfg)
        except VoiceError as exc:
            if url_request_not_sent(exc.__cause__):
                exc.outcome_unknown = False
                self.budget.release_not_sent(res[0])
            elif exc.outcome_unknown:
                self.budget.settle_upper_bound(res[0], accounting='minimax-voice-usage-unknown')
            else:
                self.budget.settle_estimate(res, 'minimax-voice-failed', settled_amount=0)
            raise
        except BaseException:
            self.budget.settle_upper_bound(res[0], accounting='minimax-voice-usage-unknown')
            raise
        self.budget.settle_estimate(res, 'minimax-voice', settled_amount=amount)
        mid = uuid.uuid4().hex
        filename = mid + '.mp3'
        try:
            atomic_write_bytes(self.media_root / filename, audio, mode=None)
        except OSError as exc:
            raise VoiceError('语音已经生成，但无法保存到本机。') from exc
        return {'id': mid, 'filename': filename, 'path': f'media/{filename}', 'mime': 'audio/mpeg', 'name': 'voice message'}

    def discard(self, media):
        try:
            (self.media_root / media['filename']).unlink(missing_ok=True)
        except (OSError, KeyError, TypeError):
            pass


SENSEVOICE_METADATA_TAG = re.compile(
    r'<\|(?:zh|en|yue|ja|ko|nospeech|HAPPY|SAD|ANGRY|NEUTRAL|FEARFUL|DISGUSTED|SURPRISED|'
    r'EMO_UNKNOWN|BGM|Speech|Applause|Laughter|Cry|Sneeze|Breath|Cough|Sing|Speech_Noise|'
    r'withitn|woitn|GBG|Event_UNK)\|>', re.I)
SENSEVOICE_EVENT_EMOJI_PREFIX = re.compile(rf'^(?:[{re.escape("🎼👏😀😭🤧😷")}]\s*)+')
SENSEVOICE_EMOTION_EMOJI_SUFFIX = re.compile(rf'\s*[{re.escape("😊😔😞😡😰🤢😮")}]+$')
VOICE_NO_SPEECH_ERROR = '没有识别到说话内容，可以重试识别。'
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


def clean_voice_transcript(text):
    text = SENSEVOICE_EVENT_EMOJI_PREFIX.sub('', SENSEVOICE_METADATA_TAG.sub('', text).strip())
    return SENSEVOICE_EMOTION_EMOJI_SUFFIX.sub('', text).strip()


def voice_transport_category(exc):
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
    return ('socket' if isinstance(reason, OSError) else 'transport'), reason


def transcribe_voice(config_root, raw, mime, name):
    from dotenv import dotenv_values
    key = (dotenv_values(env_file(config_root), interpolate=False, encoding='utf-8-sig').get('EMBED_API_KEY') or '').strip()
    if not key:
        return None, '语音识别密钥未配置。'
    try:
        started, b = time.monotonic(), '----veil-' + secrets.token_hex(12)
        body = (f'--{b}\r\nContent-Disposition: form-data; name="model"\r\n\r\nFunAudioLLM/SenseVoiceSmall\r\n'
                f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                f'Content-Type: {mime}\r\n\r\n'
            ).encode() + raw + f'\r\n--{b}--\r\n'.encode()
        req = Request('https://api.siliconflow.cn/v1/audio/transcriptions', data=body,
                      headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'multipart/form-data; boundary=' + b})
        with urlopen(req, timeout=45) as resp:
            trace_id = getattr(resp, 'headers', {}).get('x-siliconcloud-trace-id', '')
            result = json.loads(resp.read().decode('utf-8'))
        transcript = result.get('text') if isinstance(result, dict) else None
        if not isinstance(transcript, str):
            raise ValueError('invalid transcript')
        transcript = clean_voice_transcript(transcript)
        if not transcript:
            logger.info('SenseVoice found no speech: audio_bytes=%d', len(raw))
            return None, VOICE_NO_SPEECH_ERROR
        logger.info('SenseVoice transcription complete: elapsed_seconds=%.2f audio_bytes=%d trace_id=%s',
                    time.monotonic() - started, len(raw), trace_id or 'unavailable')
        return transcript, None
    except HTTPError as exc:
        logger.warning('SenseVoice HTTP failure: category=%s status=%s', 'proxy' if exc.code == 407 else 'http', exc.code)
        return None, ('语音识别代理认证失败（HTTP 407），请检查代理设置。' if exc.code == 407 else
                      f'语音识别服务返回 HTTP {exc.code}，请检查密钥或服务权限。' if exc.code in (401, 403) else
                      f'语音识别服务返回 HTTP {exc.code}，请稍后重试。')
    except (URLError, TimeoutError, socket.timeout) as exc:
        cat, reason = voice_transport_category(exc)
        logger.warning('SenseVoice transport failure: category=%s exception=%s errno=%s winerror=%s',
                       cat, type(reason).__name__, getattr(reason, 'errno', None), getattr(reason, 'winerror', None))
        return None, VOICE_TRANSPORT_ERRORS[cat]
    except (OSError, ValueError) as exc:
        logger.warning('SenseVoice response failure: exception=%s', type(exc).__name__)
        return None, 'SenseVoice 返回内容无法解析或没有文字，录音已保留；可以重试识别。'
