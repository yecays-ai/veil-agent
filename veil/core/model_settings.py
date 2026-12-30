"""Per-character model catalog, protocol/capability declarations, role routing, and .env key storage."""
import base64
from dataclasses import replace
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import threading

from veil.core.agent_types import RequestNotSent, format_cny
from veil.core.chatgpt_plan import PLAN_LOGIN, PLAN_PROTOCOL, PLAN_URL
from veil.core.facts import native_token_limits
from veil.core.runtime_env import env_file, exclusive_file_lock
from veil.paths import atomic_write_bytes, snapshot_base64, sync_directory

BUILTIN_PREFIX = 'builtin:'
OPTIONAL_ROLES = ('delegate', 'image_gen', 'translation')
ROLES = ('peter', 'autonomy', 'dream', 'glance', *OPTIONAL_ROLES)
GLANCE_DEFAULT_MODEL = 'grok-4.6'
PROTOCOLS = ('openai', 'gemini_native')
INPUT_MODALITIES = ('text', 'image', 'audio', 'pdf', 'video')
PROTOCOL_FIELDS = ('requires_user_wake',)
MODEL_CAPABILITIES = ('provider_output_tokens', 'reasoning_field', 'input_modalities', *PROTOCOL_FIELDS)
FOLLOW_CHAT = 'follow-chat'
ROLE_LABELS = {'peter': '聊天', 'autonomy': '自主活动', 'dream': 'Dream',
               'glance': '瞄一眼', 'delegate': '委派任务', 'image_gen': '生图模型', 'translation': '翻译'}
DEFAULT_DAILY, DEFAULT_MONTHLY, MAX_DAILY_CAP = Decimal('10'), Decimal('300'), Decimal(1000)
DEFAULT_MAX_INPUT, MAX_OUTPUT_TOKENS = 32768, 2_000_000
BASIC_REQUEST_FIELDS = frozenset({'temperature', 'top_p', 'max_tokens', 'reasoning_effort'})
ROUTE_REQUEST_FIELDS = (BASIC_REQUEST_FIELDS - {'max_tokens'}) | {'extra_body', 'extra_headers'}
REQUEST_FIELDS = BASIC_REQUEST_FIELDS | ROUTE_REQUEST_FIELDS
PROTECTED_BODY = frozenset({'model', 'messages', 'tools', 'tool_choice', 'stream', 'max_tokens',
                            'response_format', 'api_key', 'authorization', 'n'})
MAX_ENDPOINTS, MAX_MODELS = 20, 60
TOKEN_PRICES = {'input_cny_per_million': '输入价格', 'cached_input_cny_per_million': '缓存输入价格', 'output_cny_per_million': '输出价格'}
ID_PATTERN = re.compile(r'[em][0-9a-f]{6}')
_ENV_LOCK = threading.RLock()


class SettingsError(ValueError):
    """Validation or persistence error shown directly on the settings page."""


class SettingsConflict(SettingsError):
    """Settings changed on disk before this edit could be saved."""


def _decimal(value, label, *, allow_zero=False, maximum=None):
    try:
        res = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise SettingsError(f'{label}要填数字。') from None
    if not res.is_finite() or res < 0 or (res == 0 and not allow_zero):
        raise SettingsError(f'{label}要大于 0。')
    if maximum is not None and res > maximum:
        raise SettingsError(f'{label}不能超过 {maximum}。')
    return res


def _token_prices(row, *, builtin=False):
    ik, ck, ok = TOKEN_PRICES
    labels = {k: k for k in TOKEN_PRICES} if builtin else TOKEN_PRICES
    entered = _decimal(row.get(ik), labels[ik], allow_zero=builtin, maximum=Decimal(10000))
    output = _decimal(row.get(ok), labels[ok], allow_zero=builtin, maximum=Decimal(10000))
    craw = row.get(ck)
    cached = entered if not builtin and craw in (None, '') else _decimal(craw, labels[ck], allow_zero=True, maximum=Decimal(10000) if builtin else None)
    if cached > entered:
        raise SettingsError('缓存输入价格不能比输入价格高。')
    return {ik: entered, ok: output, ck: cached}


def _text(value, label, limit):
    if not isinstance(value, str) or not (value := value.strip()) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise SettingsError(f'{label}不能为空、过长或含有特殊字符。')
    return value


def _base_url(value):
    value = _text(value, '接口地址', 300).rstrip('/')
    if not re.fullmatch(r'https://[A-Za-z0-9.-]+(:\d{1,5})?(/[A-Za-z0-9._~/-]*)?', value):
        raise SettingsError('接口地址要以 https:// 开头，例如 https://api.example.com/v1')
    return value


def _key(value):
    value = value.strip()
    if not value or len(value) > 500 or any(c.isspace() or ord(c) < 33 for c in value) or "'" in value:
        raise SettingsError('API Key 看起来不对：不能有空格或引号。')
    return value


def _validate_extra(body, *, nested=False):
    if isinstance(body, list):
        for v in body:
            _validate_extra(v, nested=True)
    elif isinstance(body, dict):
        for k, v in body.items():
            if k in ('budget_tokens', 'thinking_budget_tokens', 'max_completion_tokens'):
                if type(v) is not int or v <= 0:
                    raise SettingsError('Token 参数必须为正整数。')
            elif (not isinstance(k, str) or (not nested and k.casefold() in PROTECTED_BODY)
                  or re.search(r'key|token|secret|password|authorization|cookie', k, re.I)):
                raise SettingsError('自定义请求体包含保留字段或凭据字段。')
            _validate_extra(v, nested=True)


def _validate_options(value):
    if not isinstance(value, dict) or set(value) - REQUEST_FIELDS:
        raise SettingsError('高级参数包含不支持的字段。')
    for k, hi in (('temperature', 2), ('top_p', 1)):
        if k in value and (type(value[k]) not in (int, float) or not math.isfinite(value[k]) or not 0 <= value[k] <= hi):
            raise SettingsError(f'{k} 超出范围。')
    if 'max_tokens' in value and (type(value['max_tokens']) is not int or not 1 <= value['max_tokens'] <= MAX_OUTPUT_TOKENS):
        raise SettingsError('输出长度必须在 1 到 2000000 tokens 之间。')
    if 'reasoning_effort' in value and value['reasoning_effort'] not in ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'):
        raise SettingsError('推理强度只能是 none、minimal、low、medium、high、xhigh 或 max。')
    body = value.get('extra_body', {})
    if not isinstance(body, dict):
        raise SettingsError('自定义请求体必须是有效 JSON。')
    _validate_extra(body)
    try:
        if len(json.dumps(body, ensure_ascii=False, allow_nan=False)) > 4096:
            raise SettingsError('自定义请求体过长。')
    except (TypeError, ValueError):
        raise SettingsError('自定义请求体必须是有效 JSON。') from None
    headers = value.get('extra_headers', {})
    if not isinstance(headers, dict) or len(headers) > 12:
        raise SettingsError('自定义请求头格式无效或数量过多。')
    for name, content in headers.items():
        if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,60}', name)
                or re.search(r'authorization|cookie|key|token|secret|password|host|content-length', name, re.I)
                or not isinstance(content, str) or not content or len(content) > 256
                or not content.isprintable() or re.search(r'(?i)(sk-|gh[pousr]_|bearer\s)', content)):
            raise SettingsError('自定义请求头不能包含凭据或受保护字段。')
    return {k: v for k, v in value.items() if k in BASIC_REQUEST_FIELDS or v}


def _protocol_overrides(raw):
    values = {k: raw[k] for k in PROTOCOL_FIELDS if k in raw}
    if 'requires_user_wake' in values and type(values['requires_user_wake']) is not bool:
        raise SettingsError('系统唤醒边界必须是布尔值。')
    return values


def _check_modalities(modalities, *, unique=False):
    if (not isinstance(modalities, list) or 'text' not in modalities
            or any(item not in INPUT_MODALITIES for item in modalities)
            or (unique and len(set(modalities)) != len(modalities))):
        raise SettingsError('输入能力只能包含 text、image、audio、pdf、video，且必须包含 text。')
    return list(dict.fromkeys(modalities))


def _route_key(provider):
    if not provider:
        return None
    parts = [provider.get('api_key_env'), (provider.get('base_url') or '').rstrip('/'),
             provider.get('model'), provider.get('protocol', 'openai')]
    return json.dumps(parts, ensure_ascii=False, separators=(',', ':'))


def billing_route_key(provider):
    # Keep editable labels and raw endpoint details out of the ledger identity.
    return hashlib.sha256(_route_key(provider).encode('utf-8')).hexdigest()


def request_options_for(provider, data, role):
    generic = data.get('request_options', {}).get(role, {})
    by_route = data.get('route_request_options', {}).get(role, {})
    scoped = by_route.get(_route_key(provider), {})
    if provider and provider.get('protocol') == PLAN_PROTOCOL:
        return {k: v for k, v in (scoped or {}).items() if k == 'reasoning_effort'}
    return {**generic, **(scoped or {})}


def output_capacity(provider, data, role, tool_turn):
    options = provider.get('_request_options')
    if options is None:
        options = request_options_for(provider, data, role)
    native_out, native_win = native_token_limits(provider)
    caps = (data.get('output_limits', {}).get('tools' if tool_turn else 'chat') if tool_turn is not None else None,
            provider.get('max_output_tokens'),
            provider.get('provider_output_tokens'), options.get('max_tokens'),
            options.get('extra_body', {}).get('max_completion_tokens'), native_out)
    return min(filter(None, caps), default=None), native_win


def request_output_capacity(cfg, role, tool_turn):
    return output_capacity(cfg.provider, cfg.models.data, role, tool_turn) if getattr(cfg, 'models', None) is not None else (None, None)


def _provider_name(model_id, provider):
    return model_id.removeprefix(BUILTIN_PREFIX) if model_id.startswith(BUILTIN_PREFIX) else provider['endpoint_name']


def activity_paused(cfg, role):
    models = getattr(cfg, 'models', None)
    return models is not None and (models.blocked or models.primary_id(role) is None)


def request_config(cfg, role, default, *, ceiling=False, chat_limit=True):
    models = getattr(cfg, 'models', None)
    if models is None:
        p = dict(cfg.provider)
        default = default or p['max_input_tokens']
        lim, _ = output_capacity(p, {}, role, False if chat_limit else None)
        return replace(cfg, provider=p, max_output_tokens=min(default, lim) if lim else default)
    if models.blocked:
        raise SettingsError('模型设置保存未完成；已停止模型请求，请重启恢复。')
    rev, data = models.revision, models.data
    mid = models._effective_id(data, role)
    if not (p := models._provider(data, mid)):
        raise SettingsError('请先在模型设置里选择可用的模型。')
    follow = role == 'dream' and models._selected(data, role) == FOLLOW_CHAT
    options = request_options_for(p, data, 'peter' if follow else role)
    if role == 'dream':
        options.pop('max_tokens', None)
        extra = dict(options.get('extra_body', {}))
        if 'max_completion_tokens' in extra:
            extra['max_completion_tokens'] = None  # Keep the endpoint's field name, not the chat cap.
        if options.get('reasoning_effort') or extra.get('reasoning_effort'):
            p.pop('thinking', None)
            extra.pop('thinking', None)
            extra.pop('thinkingConfig', None)
        if extra or 'extra_body' in options:
            options['extra_body'] = extra
        p['_follow_chat'] = follow
    p['_request_options'], p['_settings_revision'] = options, rev
    default = default or p['max_input_tokens']
    lim, _ = output_capacity(p, data, role, False if chat_limit else None)
    if models.blocked or models.revision != rev or models.data is not data:
        raise SettingsError('准备模型请求时设置已变更，本次未发送。')
    out = (min(default, lim) if ceiling else lim) if lim else default
    return replace(cfg, provider=p, provider_name=_provider_name(mid, p), max_output_tokens=out)


def read_request_key(root, models, provider):
    from dotenv import dotenv_values
    rev = provider.get('_settings_revision')
    ok = lambda: rev is None or (models is not None and not models.blocked and models.revision == rev and not models.journal.exists())
    if not ok():
        raise RequestNotSent('模型接口设置正在更新，本次未发送。')
    values = dotenv_values(env_file(root), interpolate=False, encoding='utf-8-sig')
    if not ok():
        raise RequestNotSent('模型接口设置正在更新，本次未发送。')
    return (values.get(provider['api_key_env']) or '').strip()


def basic_request_update(payload):
    item = payload.get('request_parameters')
    if (set(payload) != {'request_parameters'} or not isinstance(item, dict)
            or set(item) != {'role', 'values'} or item['role'] not in ROLES
            or not isinstance(item['values'], dict) or set(item['values']) - BASIC_REQUEST_FIELDS):
        raise SettingsError('高级参数格式无效。')
    return item['role'], item['values']


class ModelSettings:
    def __init__(self, root, character_id, builtins, default_name):
        self.root, self.env_path = Path(root), env_file(Path(root))
        self.path = self.root / 'data' / character_id / 'models.json'
        self.journal = self.root / f'.env.models-{character_id}.pending'
        self.env_stage = self.root / f'.env.models-{character_id}.stage'
        self.builtins, self.default = dict(builtins), BUILTIN_PREFIX + default_name
        self.lock, self.env_lock, self.lock_path = threading.RLock(), _ENV_LOCK, self.path.with_name('models.json.lock')
        self.blocked, self.revision, self._source_bytes = False, 0, None
        with _ENV_LOCK, self.lock, exclusive_file_lock(self.lock_path):
            self._recover()
            self._load()

    def _current_bytes(self):
        return self.path.read_bytes() if self.path.exists() else None

    def _load(self):
        raw = self._read()
        # Keep old selections for rollback without resolving them or exposing them as live routes.
        retired = {key: raw[key].pop('background') for key in ('use', 'request_options', 'route_request_options')
                   if isinstance(raw.get(key), dict) and 'background' in raw[key]}
        self.data = self._clean(raw)
        self._retired_background = retired
        self._source_bytes = self._current_bytes()

    def configuration_revision(self):
        return hashlib.sha256(self._source_bytes or b'').hexdigest()

    def _check_source(self):
        if self._current_bytes() != self._source_bytes:
            raise SettingsConflict('模型配置已被另一个进程修改；请核对最新设置后重试。')

    def _publish(self, data):
        self.data, self._source_bytes, self.revision = data, self._current_bytes(), self.revision + 1

    def reload(self):
        with _ENV_LOCK, self.lock, exclusive_file_lock(self.lock_path):
            if self.blocked or self.journal.exists():
                self._recover()
            self._load()
            self.revision += 1
        return self.public()

    def _env_values(self):
        try:
            from dotenv import dotenv_values
            return dotenv_values(self.env_path, interpolate=False, encoding='utf-8-sig')
        except (OSError, UnicodeError):
            return {}

    def _key_available(self, provider, env=None):
        if provider.get('protocol') == PLAN_PROTOCOL:
            from veil.core.chatgpt_plan import connected
            return connected(self.root)
        return bool(((self._env_values() if env is None else env).get(provider.get('api_key_env') or '') or '').strip())

    def _recover(self):
        if not self.journal.exists():
            self.blocked = False
            try:
                self.env_stage.unlink(missing_ok=True)
            except OSError:
                pass
            return
        try:
            rec = json.loads(self.journal.read_text(encoding='utf-8'))
            if rec['state'] == 'prepared':
                for path, key in ((self.env_path, 'env'), (self.path, 'models')):
                    if key not in rec:
                        continue
                    if rec[key] is None:
                        path.unlink(missing_ok=True)
                        if path.parent.exists():
                            sync_directory(path.parent)
                    else:
                        atomic_write_bytes(path, base64.b64decode(rec[key], validate=True), rec.get('env_mode', 0o600) if key == 'env' else 0o600)
            elif rec['state'] != 'committed':
                raise ValueError('bad transaction state')
            self.journal.unlink()
            sync_directory(self.journal.parent)
            self.env_stage.unlink(missing_ok=True)
            self.blocked = False
        except (OSError, ValueError, KeyError, TypeError):
            self.blocked = True
            raise SettingsError('模型设置上次保存未完成且无法自动恢复；已停止模型请求，请检查磁盘权限并保留配置文件。') from None

    def _read(self):
        try:
            val = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, UnicodeError):
            raise SettingsError('模型配置 models.json 无法读取或解析；原文件已保留，请修复后重启。') from None
        if not isinstance(val, dict):
            raise SettingsError('模型配置 models.json 顶层必须是对象；原文件已保留。')
        return val

    def _clean(self, raw):
        for field, kind in (('endpoints', list), ('models', list), ('use', dict), ('limits', dict)):
            if field in raw and not isinstance(raw[field], kind):
                raise SettingsError(f'模型配置 models.json 的 {field} 格式错误；原文件已保留。')
        try:
            endpoints, models, _ = self._catalog(raw.get('endpoints', ()), raw.get('models', ()))
        except (SettingsError, TypeError, AttributeError) as exc:
            raise SettingsError(f'模型配置 models.json 的接口或模型无效：{exc}；原文件已保留。') from None
        data = {'endpoints': endpoints, 'models': models, 'use': {}}
        for role, val in (raw.get('use') or {}).items():
            if role not in ROLES or (role in ('autonomy', 'dream') and val == FOLLOW_CHAT) or (role in OPTIONAL_ROLES and val in (None, '')):
                continue
            if not self._choice_ok(data, role, val):
                raise SettingsError(f'模型配置 models.json 中 {role} 选中的模型不存在或无效；原文件已保留。')
            data['use'][role] = val
        try:
            data['limits'] = self._limits(raw['limits']) if raw.get('limits') else {}
        except SettingsError as exc:
            raise SettingsError(f'模型配置 models.json 的费用上限无效：{exc}；原文件已保留。') from None
        data.update(self._settings_options(raw, persisted=True))
        data['authorized_models'] = self._authorized_models(data, raw.get('authorized_models', []))
        profiles = raw.get('route_request_options', {})
        if not isinstance(profiles, dict) or any(r not in ROLES or not isinstance(v, dict) for r, v in profiles.items()):
            raise SettingsError('模型专属请求参数格式无效。')
        data['route_request_options'] = {
            r: {k: {n: v for n, v in self._request_options({r: o}).get(r, {}).items() if n in ROUTE_REQUEST_FIELDS} for k, o in by.items()}
            for r, by in profiles.items()
        }
        try:
            if any(not isinstance(parts := json.loads(key), list) or len(parts) != 4
                   for by in profiles.values() for key in by):
                raise ValueError
        except (TypeError, ValueError):
            raise SettingsError('Old model route keys require conversion with VEIL 41d7e65b.') from None
        if any(set(values) & ROUTE_REQUEST_FIELDS for values in data['request_options'].values()):
            raise SettingsError('Old generic request options require conversion with VEIL 41d7e65b.')
        return data

    def _settings_options(self, fields, *, persisted=False):
        return {'request_options': self._request_options(fields.get('request_options', {})),
                'presets': self._presets(fields.get('presets', {})),
                'builtin_overrides': self._builtin_overrides(fields.get('builtin_overrides', {}), persisted=persisted),
                'output_limits': self._output_limits(fields.get('output_limits', {}))}

    def _authorized_models(self, data, raw):
        if raw is None:
            return []
        if not isinstance(raw, list) or any(not isinstance(i, str) or self._provider(data, i) is None for i in raw):
            raise SettingsError('授权候选模型不存在或无效；原文件已保留。')
        return list(dict.fromkeys(raw))

    @staticmethod
    def _output_limits(raw):
        if not isinstance(raw, dict) or set(raw) - {'chat', 'tools'} or any(type(v) is not int or not 1 <= v <= MAX_OUTPUT_TOKENS for v in raw.values()):
            raise SettingsError('输出上限必须在 1 到 2000000 tokens 之间。')
        return dict(raw)

    def output_for(self, provider, role='peter'):
        defaults = self.effective_output_limits()
        return (output_capacity(provider, self.data, role, False)[0] or defaults['chat'],
                output_capacity(provider, self.data, role, True)[0] or defaults['tools'])

    def effective_output_limits(self):
        return {**getattr(self, 'output_defaults', {'chat': 1024, 'tools': 1024}), **self.data['output_limits']}

    def _builtin_overrides(self, raw, *, persisted=False):
        allowed = {'model', 'base_url', 'thinking', 'max_input_tokens', 'max_output_tokens',
                   'reasoning_field', 'input_modalities', 'protocol', *TOKEN_PRICES, *PROTOCOL_FIELDS}
        if not isinstance(raw, dict) or set(raw) - set(self.builtins):
            raise SettingsError('内置模型配置无效。')
        result = {}
        for name, value in raw.items():
            if persisted and isinstance(value, dict) and 'supports_tools' in value:
                value = {k: v for k, v in value.items() if k != 'supports_tools'}
            if not isinstance(value, dict) or set(value) - allowed:
                raise SettingsError('内置模型字段无效。')
            _protocol_overrides(value)
            merged = {**self.builtins[name], **value}
            _text(merged['model'], '内置模型名', 200)
            merged['base_url'] = _base_url(merged['base_url'])
            if merged.get('thinking', 'enabled') not in ('enabled', 'disabled'):
                raise SettingsError('思考模式无效。')
            if type(merged['max_input_tokens']) is not int or not 4096 <= merged['max_input_tokens'] <= MAX_OUTPUT_TOKENS:
                raise SettingsError('最长输入要在 4096 到 2000000 tokens 之间。')
            if 'max_output_tokens' in value and (type(value['max_output_tokens']) is not int or not 1 <= value['max_output_tokens'] <= MAX_OUTPUT_TOKENS):
                raise SettingsError('内置模型输出上限必须在 1 到 2000000 tokens 之间。')
            if merged.get('reasoning_field', '') not in ('', 'reasoning_content', 'reasoning'):
                raise SettingsError('推理字段只能是 reasoning_content 或 reasoning。')
            if 'protocol' in value and value['protocol'] not in PROTOCOLS:
                raise SettingsError('模型协议只能是 openai 或 gemini_native。')
            if 'input_modalities' in merged:
                merged['input_modalities'] = _check_modalities(merged['input_modalities'], unique=True)
            merged.update(_token_prices(merged, builtin=True))
            result[name] = {k: str(merged[k]) if k.endswith('_cny_per_million') else merged[k] for k in value}
        return result

    def _effective_id(self, data, role):
        sel = self._selected(data, role)
        if sel == FOLLOW_CHAT or (role == 'delegate' and sel is None):
            sel = self._selected(data, 'peter')
        return sel if self._choice_ok(data, role, sel) else None

    def _active_provider(self, data, role):
        return self._provider(data, self._effective_id(data, role)) or {}

    def _store_options(self, data, options, *, previous):
        profiles, generic = data['route_request_options'], {}
        data['request_options'] = generic
        for role in ROLES:
            cur = options.get(role, {})
            active = self._active_provider(data, role)
            if active.get('protocol') == PLAN_PROTOCOL:
                if set(cur) - {'reasoning_effort'}:
                    raise SettingsError('ChatGPT 订阅仅支持设置推理强度 reasoning_effort，无法指定输出上限。')
                cur = {**cur, **previous['request_options'].get(role, {})}
            if basic := {k: v for k, v in cur.items() if k not in ROUTE_REQUEST_FIELDS}:
                generic[role] = basic
            route = _route_key(active)
            before = self._active_provider(previous, role)
            scoped = {k: v for k, v in cur.items() if k in ROUTE_REQUEST_FIELDS}
            if route is None or _route_key(before) != route:
                old = request_options_for(before, previous, role)
                if scoped and any(old.get(k) != v for k, v in scoped.items()):
                    raise SettingsError('请先保存模型选择，再设置该模型的专属请求参数。')
                continue
            if scoped or route in profiles.get(role, {}):
                by = profiles.setdefault(role, {})
                if scoped:
                    by[route] = scoped
                else:
                    by.pop(route, None)
                if not by:
                    profiles.pop(role, None)

    def _public_options(self, data):
        return {r: o for r in ROLES if (o := request_options_for(self._active_provider(data, r), data, r))}

    @staticmethod
    def _request_options(raw):
        if not isinstance(raw, dict) or raw.keys() - set(ROLES):
            raise SettingsError('高级参数用途无效。')
        return {r: o for r, v in raw.items() if (o := _validate_options(v))}

    @staticmethod
    def _presets(raw):
        if not isinstance(raw, dict) or len(raw) > 12 or any(not isinstance(n, str) or not re.fullmatch(r'[\w\u4e00-\u9fff -]{1,40}', n) for n in raw):
            raise SettingsError('预设格式或名称无效。')
        return {n: _validate_options(v) for n, v in raw.items()}

    def _catalog(self, endpoints_in, models_in, *, current=None):
        endpoints, models, keys, changed_urls = {}, {}, {}, set()
        editing = current is not None
        old_ep = {e['id']: e for e in current['endpoints']} if editing else {}
        old_m = {m['id']: m for m in current['models']} if editing else {}
        for item in endpoints_in:
            if not isinstance(item, dict):
                raise SettingsError('设置格式不对。')
            eid = item.get('id')
            if not (isinstance(eid, str) and ID_PATTERN.fullmatch(eid) and eid[0] == 'e'):
                eid = next(c for c in ('e' + secrets.token_hex(3) for _ in range(64)) if c not in (old_ep.keys() | endpoints.keys()))
            ep = {'id': eid, 'name': _text(item.get('name'), '接口名字', 40),
                  'base_url': _base_url(item.get('base_url')), 'key_env': f'VEIL_KEY_{eid.upper()}'}
            if eid in endpoints:
                raise SettingsError('两个接口不能使用相同 ID。')
            prev = old_ep.get(eid)
            auth = item.get('auth', (prev or {}).get('auth', 'api_key'))
            if auth not in ('api_key', PLAN_PROTOCOL):
                raise SettingsError('接口授权类型无效。')
            if prev and auth != prev.get('auth', 'api_key'):
                raise SettingsError('更改授权类型请新建接口。')
            if auth == PLAN_PROTOCOL:
                if ep['base_url'] != PLAN_URL or item.get('key'):
                    raise SettingsError('ChatGPT 订阅只允许官方地址，不填写 API Key。')
                ep['auth'] = PLAN_PROTOCOL
            endpoints[eid] = ep
            if editing and auth != PLAN_PROTOCOL:
                changed = prev is not None and ep['base_url'] != prev['base_url']
                if isinstance(k := item.get('key'), str) and k.strip():
                    keys[ep['key_env']] = _key(k)
                elif prev is None:
                    raise SettingsError(f'新接口“{ep["name"]}”要填 API Key。')
                elif changed:
                    raise SettingsError('接口地址已变更，请填写该地址的 API Key 后再保存。')
                if changed:
                    changed_urls.add(eid)
        if editing and len({e['name'] for e in endpoints.values()}) != len(endpoints):
            raise SettingsError('两个接口不能同名。')
        for item in models_in:
            if not isinstance(item, dict):
                raise SettingsError('设置格式不对。')
            prev = old_m.get(item['id'], {}) if isinstance(item.get('id'), str) else {}
            if 'input_modalities' not in item and 'input_modalities' in prev and all(item.get(k) == prev.get(k) for k in ('endpoint', 'model')):
                item = {**item, 'input_modalities': prev['input_modalities']}
            model = self._model(item, endpoints)
            if model['id'] in models:
                raise SettingsError('两个模型不能使用相同 ID。')
            if model['endpoint'] in changed_urls:
                model.pop('provider_output_tokens', None)
            models[model['id']] = model
        return list(endpoints.values()), list(models.values()), keys

    def _model(self, item, endpoint_ids):
        mid = item.get('id')
        if not (isinstance(mid, str) and ID_PATTERN.fullmatch(mid) and mid[0] == 'm'):
            mid = 'm' + secrets.token_hex(3)
        if item.get('endpoint') not in endpoint_ids:
            raise SettingsError('模型要选一个接口。')
        plan = endpoint_ids[item['endpoint']].get('auth') == PLAN_PROTOCOL
        billing = 'subscription' if plan else item.get('billing')
        if billing not in ('call', 'tokens', 'subscription'):
            raise SettingsError('计费方式要选“按次”、“按 token”或“订阅额度”。')
        model = {'id': mid, 'endpoint': item['endpoint'], 'model': _text(item.get('model'), '模型名', 200),
                 'label': _text(item['label'], '显示名', 40) if str(item.get('label') or '').strip() else '',
                 'thinking': item.get('thinking', True) is not False, 'billing': billing}
        if billing == 'call':
            model['cny_per_call'] = str(_decimal(item.get('cny_per_call'), '每次价格', maximum=Decimal(100)))
        elif billing == 'tokens':
            model.update({k: str(v) for k, v in _token_prices(item).items()})
        try:
            mi = int(item.get('max_input_tokens', DEFAULT_MAX_INPUT))
        except (TypeError, ValueError):
            raise SettingsError('最长输入要填整数。') from None
        if not 4096 <= mi <= MAX_OUTPUT_TOKENS:
            raise SettingsError('最长输入要在 4096 到 2000000 tokens 之间。')
        model['max_input_tokens'] = mi
        if type(adv := item.get('provider_output_tokens')) is int and 0 < adv <= MAX_OUTPUT_TOKENS:
            model['provider_output_tokens'] = adv
        if (rf := str(item.get('reasoning_field') or '').strip()) not in ('', 'reasoning_content', 'reasoning'):
            raise SettingsError('推理字段只能是 reasoning_content 或 reasoning。')
        if rf:
            model['reasoning_field'] = rf
        proto = PLAN_PROTOCOL if plan else item.get('protocol') or 'openai'
        if not plan and proto not in PROTOCOLS:
            raise SettingsError('模型协议只能是 openai 或 gemini_native。')
        if proto != 'openai':
            model['protocol'] = proto
        if plan:
            model['input_modalities'] = ['text', 'image']
        elif item.get('input_modalities') is not None:
            model['input_modalities'] = _check_modalities(item['input_modalities'])
        model.update(_protocol_overrides(item))
        return model

    @staticmethod
    def _limits(raw):
        daily = _decimal(raw.get('daily_cny', DEFAULT_DAILY), '每天上限', maximum=MAX_DAILY_CAP)
        monthly = _decimal(raw.get('monthly_cny', DEFAULT_MONTHLY), '每月上限', maximum=Decimal(30000))
        if monthly < daily:
            raise SettingsError('每月上限不能比每天上限小。')
        return {'daily_cny': str(daily), 'monthly_cny': str(monthly)}

    def _provider(self, data, model_id):
        if not isinstance(model_id, str):
            return None
        if model_id.startswith(BUILTIN_PREFIX):
            name = model_id[len(BUILTIN_PREFIX):]
            if (base := self.builtins.get(name)) is None:
                return None
            merged = {'protocol': 'openai', **base, **data.get('builtin_overrides', {}).get(name, {})}
            return {**merged, **{k: Decimal(merged[k]) for k in TOKEN_PRICES}}
        model = next((m for m in data['models'] if m['id'] == model_id), None)
        ep = model and next((e for e in data['endpoints'] if e['id'] == model['endpoint']), None)
        if not ep:
            return None
        p = {'model': model['model'], 'base_url': ep['base_url'], 'api_key_env': ep['key_env'],
             'protocol': model.get('protocol', 'openai'), 'billing': model['billing'],
             'thinking': 'enabled' if model['thinking'] else 'disabled',
             'max_input_tokens': model['max_input_tokens'], 'label': model['label'] or model['model'], 'endpoint_name': ep['name'],
             **{k: model[k] for k in MODEL_CAPABILITIES if k in model},
             **{k: Decimal(model.get(k, 0)) for k in TOKEN_PRICES}}
        if model['billing'] == 'call':
            p['cny_per_call'] = Decimal(model['cny_per_call'])
        return p

    def _choice_ok(self, data, role, model_id):
        if role in ('glance', 'autonomy', 'dream') and model_id == FOLLOW_CHAT:
            return True
        p = self._provider(data, model_id)
        return p is not None and (role != 'image_gen' or p.get('protocol') != PLAN_PROTOCOL)

    def selected(self, role):
        with self.lock:
            return self._selected(self.data, role)

    def _selected(self, data, role):
        if role not in ROLES:
            raise SettingsError('不认识的用途。')
        if role in data['use']:
            return data['use'][role]
        if role in OPTIONAL_ROLES:
            return None
        if role == 'glance':
            for m in data['models']:
                if GLANCE_DEFAULT_MODEL in f"{m['label']} {m['model']}".lower() and self._choice_ok(data, role, m['id']):
                    return m['id']
            for name, p in self.builtins.items():
                if GLANCE_DEFAULT_MODEL in f"{name} {p['model']}".lower():
                    return BUILTIN_PREFIX + name
        return FOLLOW_CHAT if role in ('autonomy', 'glance', 'dream') else self.default

    def chosen(self, role):
        if choice := self.startup_choice(role):
            return choice
        if role == 'image_gen':
            raise SettingsError('尚未配置可选生图模型。')
        raise SettingsError(f'还没有可用的{ROLE_LABELS[role]}模型；请先在模型设置里选择。')

    def startup_choice(self, role):
        with self.lock:
            if self.blocked:
                raise SettingsError('模型设置保存未完成；已停止模型请求，请重启恢复。')
            mid = self._effective_id(self.data, role)
            if mid:
                p = self._provider(self.data, mid)
                return mid, _provider_name(mid, p), p

    def primary_id(self, role='peter'):
        with self.lock:
            return self._effective_id(self.data, role)

    def is_authorized(self, model_id, *, role='peter'):
        with self.lock:
            primary = self._effective_id(self.data, role)
            if self.blocked or not primary:
                return False
            if model_id == primary:
                return True
            if model_id not in self.data['authorized_models'] or not self._choice_ok(self.data, role, model_id):
                return False
            return (self._provider(self.data, primary).get('billing') != 'subscription'
                    or self._provider(self.data, model_id).get('billing') == 'subscription')

    def authorized_candidates(self, role='peter'):
        with _ENV_LOCK, self.lock:
            if self.blocked:
                raise SettingsError('模型设置保存未完成；已停止模型请求，请重启恢复。')
            env, primary = self._env_values(), self._effective_id(self.data, role)
            items = []
            for mid in dict.fromkeys([primary, *self.data['authorized_models']]):
                if not self.is_authorized(mid, role=role):
                    continue
                p = self._provider(self.data, mid)
                p['_settings_revision'], p['_request_options'] = self.revision, request_options_for(p, self.data, role)
                items.append({'id': mid, 'name': _provider_name(mid, p), 'provider': p,
                              'is_default': mid == primary, 'authorized': True, 'key_set': self._key_available(p, env)})
            return items

    def delegate_choice(self, preferred=None):
        with _ENV_LOCK, self.lock:
            candidates = self.authorized_candidates('delegate')
            if not candidates:
                raise SettingsError('请先为子 Agent 选择可用模型。')
            if preferred and self.selected('delegate') is None:
                for candidate in candidates:
                    if candidate['id'] == preferred:
                        return candidate
            return candidates[0]

    def limits(self):
        lim = self.data['limits']
        return (Decimal(lim['daily_cny']), Decimal(lim['monthly_cny'])) if lim else (DEFAULT_DAILY, DEFAULT_MONTHLY)

    def _public_limits(self):
        daily, monthly = self.limits()
        return {'daily_cny': format_cny(daily), 'monthly_cny': format_cny(monthly)}

    def public(self):
        with self.lock:
            env = self._env_values()
            endpoints = [{'id': e['id'], 'name': e['name'], 'base_url': e['base_url'],
                          **({'auth': PLAN_PROTOCOL} if e.get('auth') == PLAN_PROTOCOL else {}),
                          'key_set': self._key_available({'protocol': e.get('auth'), 'api_key_env': e['key_env']}, env),
                          'key_hint': ('…' + k[-4:]) if len(k := (env.get(e['key_env']) or '').strip()) >= 8 and e.get('auth') != PLAN_PROTOCOL else ''}
                         for e in self.data['endpoints']]
            models = []
            for name, base in self.builtins.items():
                eff = self._provider(self.data, BUILTIN_PREFIX + name)
                models.append({
                    'id': BUILTIN_PREFIX + name, 'builtin': True, 'label': f'{base.get("label", name)}（内置）',
                    'kind': base.get('kind'), 'model': eff['model'], 'base_url': eff['base_url'],
                    'api_key_env': base['api_key_env'], 'protocol': eff.get('protocol', 'openai'),
                    'thinking': eff.get('thinking', 'enabled'), 'max_input_tokens': eff['max_input_tokens'],
                    'max_output_tokens': eff.get('max_output_tokens'), 'reasoning_field': eff.get('reasoning_field', ''),
                    **_protocol_overrides(eff), 'input_modalities': eff.get('input_modalities'),
                    **{k: str(eff[k]) for k in TOKEN_PRICES}, 'overridden': name in self.data['builtin_overrides'],
                    'endpoint_name': name, 'key_set': bool((env.get(base['api_key_env']) or '').strip()),
                })
            ep_map = {e['id']: e for e in endpoints}
            models.extend({**m, 'builtin': False, 'protocol': m.get('protocol', 'openai'),
                           'endpoint_name': ep_map.get(m['endpoint'], {}).get('name', ''),
                           'key_set': ep_map.get(m['endpoint'], {}).get('key_set', False)} for m in self.data['models'])
            choice = self.startup_choice('peter')
            use = {r: self._selected(self.data, r) for r in ROLES}
            use['peter'] = choice[0] if choice else None
            notice = ''
            if choice is None:
                notice = '还没有可用的聊天模型；请在模型设置里添加接口和模型。'
            elif not self._key_available(choice[2]):
                notice = PLAN_LOGIN if choice[2]['protocol'] == PLAN_PROTOCOL else '当前聊天模型缺少 API Key；请填写 Key 或在模型设置里重新选择。'
            return {'revision': self.configuration_revision(), 'endpoints': endpoints, 'models': models, 'use': use,
                    'use_explicit': {r: r in self.data['use'] for r in ROLES}, 'migration_notice': notice,
                    'request_options': self._public_options(self.data), 'presets': self.data['presets'],
                    'builtin_overrides': self.data['builtin_overrides'], 'output_limits': self.effective_output_limits(),
                    'output_ceiling': MAX_OUTPUT_TOKENS, 'output_limit_overrides': dict(self.data['output_limits']),
                    'authorized_models': list(self.data['authorized_models']),
                    'limits': self._public_limits()}

    def save(self, payload, *, busy=False):
        if not isinstance(payload, dict):
            raise SettingsError('设置格式不对。')
        endpoints_in, models_in = payload.get('endpoints') or [], payload.get('models') or []
        if not isinstance(endpoints_in, list) or not isinstance(models_in, list) or len(endpoints_in) > MAX_ENDPOINTS or len(models_in) > MAX_MODELS:
            raise SettingsError('接口或模型太多了。')
        with _ENV_LOCK, self.lock, exclusive_file_lock(self.lock_path):
            if self.blocked or self.journal.exists():
                self._recover()
                self._source_bytes = self._current_bytes()
            self._check_source()
            if 'revision' in payload and payload['revision'] != self.configuration_revision():
                raise SettingsConflict('模型配置已更新，请核对后重试。')
            if 'previous_limits' in payload and payload['previous_limits'] != self._public_limits():
                raise SettingsConflict('预算上限已更新，请重新打开核对后再保存。')
            if 'fallback' in payload:
                item = payload['fallback']
                if set(payload) != {'fallback'} or not isinstance(item, dict) or set(item) != {'id', 'enabled'} or not isinstance(item['id'], str) or type(item['enabled']) is not bool:
                    raise SettingsError('备用模型设置无效。')
                sel = list(self.data['authorized_models'])
                if item['enabled'] and item['id'] not in sel:
                    sel.append(item['id'])
                elif not item['enabled'] and item['id'] in sel:
                    sel.remove(item['id'])
                payload = {'authorized_models': sel}
            if 'endpoints' in payload or 'models' in payload:
                endpoints, models, new_keys = self._catalog(endpoints_in, models_in, current=self.data)
            else:
                endpoints, models, new_keys = self.data['endpoints'], self.data['models'], {}
            limits = self._limits(payload.get('limits') or {}) if 'limits' in payload else dict(self.data['limits'])
            req_opts = payload.get('request_options', self._public_options(self.data))
            if 'role_options' in payload:
                item = payload['role_options']
                if (set(payload) != {'role_options'} or not isinstance(item, dict)
                        or set(item) != {'role', 'model', 'previous', 'values'} or item['role'] not in ROLES):
                    raise SettingsError('场景参数格式无效。')
                role = item['role']
                if item['previous'] != req_opts.get(role, {}) or item['model'] != self._effective_id(self.data, role):
                    raise SettingsConflict('该场景的模型或参数已变更，请核对后重试。')
                req_opts = {**req_opts, role: item['values']}
            if 'request_parameters' in payload:
                role, values = basic_request_update(payload)
                req_opts = {**req_opts, role: {**{k: v for k, v in req_opts.get(role, {}).items() if k not in BASIC_REQUEST_FIELDS}, **values}}
            options = self._settings_options({**self.data, **payload, 'request_options': req_opts})
            if busy and (options['builtin_overrides'] != self.data['builtin_overrides']
                         or options['output_limits'] not in (self.data['output_limits'], self.effective_output_limits())):
                raise SettingsError('正在运行模型请求，请结束后再修改输出上限。')
            bkeys = payload.get('builtin_keys', {})
            if not isinstance(bkeys, dict) or set(bkeys) - set(self.builtins) or any(not isinstance(k, str) for k in bkeys.values()):
                raise SettingsError('内置模型密钥设置无效。')
            for name, key in bkeys.items():
                new_keys[self.builtins[name]['api_key_env']] = _key(key)
            data = {'endpoints': endpoints, 'models': models, 'use': {}, 'limits': limits, **options,
                    'request_options': self.data['request_options'],
                    'route_request_options': {r: dict(p) for r, p in self.data['route_request_options'].items()},
                    'authorized_models': []}
            data['authorized_models'] = (self._authorized_models(data, payload.get('authorized_models')) if 'authorized_models' in payload
                                         else [m for m in self.data['authorized_models'] if self._provider(data, m) is not None])
            use = payload.get('use') if isinstance(payload.get('use'), dict) else self.data['use']
            for role in ROLES:
                mid = use.get(role, self.data['use'].get(role))
                if role == 'dream' and mid and mid != FOLLOW_CHAT and not self._choice_ok(data, role, mid):
                    raise SettingsError('请先切换 Dream 模型再移除当前模型。')
                if not (role in ('autonomy', 'dream') and mid == FOLLOW_CHAT) and self._choice_ok(data, role, mid):
                    data['use'][role] = mid
            for role in ROLES:
                old = self._effective_id(self.data, role)
                previous = self._active_provider(self.data, role)
                if (previous.get('billing') == 'subscription'
                        and (self._provider(data, old) is None or previous.get('protocol') == PLAN_PROTOCOL)
                        and (fallback := self._active_provider(data, role)) and fallback.get('billing') != 'subscription'
                        and (role not in data['use'] or self._selected(data, role) == self._selected(self.data, role))):
                    raise SettingsError(f'请先在场景分配中切换{ROLE_LABELS[role]}模型，再删除当前订阅，以免自动切到按量付费接口。')
            if payload.keys() & {'request_options', 'request_parameters', 'role_options'}:
                self._store_options(data, options['request_options'], previous=self.data)
            ep_ids = {e['id'] for e in endpoints}
            removed = [e['key_env'] for e in self.data['endpoints'] if e['id'] not in ep_ids and e.get('auth') != PLAN_PROTOCOL]
            self._save_files(data, new_keys, removed)
            return self.public()

    def _save_files(self, data, new_keys, removed):
        if not new_keys and not removed:
            self._write(data)
            self._publish(data)
            return
        record = {'state': 'prepared', 'env': snapshot_base64(self.env_path), 'models': snapshot_base64(self.path),
                  'env_mode': stat.S_IMODE(self.env_path.stat().st_mode) if self.env_path.exists() else 0o600}
        atomic_write_bytes(self.journal, json.dumps(record).encode('utf-8'))
        try:
            self._write_env(new_keys, removed)
            self._write(data)
            atomic_write_bytes(self.journal, json.dumps({**record, 'state': 'committed'}).encode('utf-8'))
        except Exception:
            self._recover()
            self._source_bytes = self._current_bytes()
            raise
        self._publish(data)
        try:
            self.journal.unlink()
            sync_directory(self.journal.parent)
        except OSError:
            pass

    def use(self, role, model_id):
        if role not in ROLES:
            raise SettingsError('不认识的用途。')
        with _ENV_LOCK, self.lock, exclusive_file_lock(self.lock_path):
            if self.blocked or self.journal.exists():
                raise SettingsError('模型设置保存未完成；请重启恢复后再切换。')
            self._check_source()
            use = dict(self.data['use'])
            clear = (role in OPTIONAL_ROLES and model_id in (None, '')) or (role in ('autonomy', 'dream') and model_id == FOLLOW_CHAT)
            if clear:
                use.pop(role, None)
            elif not self._choice_ok(self.data, role, model_id):
                raise SettingsError('这个模型已经不在列表里了。')
            else:
                use[role] = model_id
            data = {**self.data, 'use': use}
            self._write(data)
            self._publish(data)
            choice = None if clear else self.startup_choice(role)
            return choice or (None, None, None)

    def _write(self, data):
        saved = {**data, 'model_schema': 2}
        for key, value in self._retired_background.items():
            saved[key] = {**saved[key], 'background': value}
        atomic_write_bytes(self.path, (json.dumps(saved, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))

    def _write_env(self, new_keys, removed):
        from dotenv import set_key, unset_key
        staged = self.env_stage
        try:
            if self.env_path.exists():
                shutil.copy2(self.env_path, staged)
            else:
                staged.write_text('', encoding='utf-8')
            os.chmod(staged, stat.S_IMODE(self.env_path.stat().st_mode) if self.env_path.exists() else 0o600)
            for name, val in new_keys.items():
                set_key(staged, name, val, quote_mode='always', encoding='utf-8')
            for name in removed:
                if name not in new_keys:
                    unset_key(staged, name, encoding='utf-8')
            with staged.open('rb+') as stream:
                os.fsync(stream.fileno())
            os.replace(staged, self.env_path)
            sync_directory(self.env_path.parent)
        finally:
            staged.unlink(missing_ok=True)

    def fetch_models(self, endpoint_id=None, *, base_url=None, key=None, timeout=15.0):
        """Fetch available model IDs from an OpenAI-compatible or Gemini-native /models endpoint."""
        import httpx
        ep = None
        if isinstance(endpoint_id, str) and (tid := endpoint_id.strip()):
            with self.lock:
                ep = next((dict(e) for e in self.data['endpoints'] if e['id'] == tid), None)
            if ep is None:
                raise SettingsError('选中的接口不存在，请刷新模型设置后重试。')
        if ep and ep.get('auth') == PLAN_PROTOCOL:
            from veil.core.chatgpt_plan import PlanError, models
            if key or (base_url and _base_url(base_url) != PLAN_URL):
                raise SettingsError('ChatGPT 订阅只允许官方地址，不能提供 API Key。')
            try:
                return [{'id': slug, 'display_name': display} for slug, display in models(self.root)]
            except PlanError as exc:
                raise SettingsError(str(exc)) from exc
        url = _base_url(base_url) if isinstance(base_url, str) and base_url.strip() else (ep['base_url'] if ep else '')
        if not url:
            raise SettingsError('请先填写接口地址。')
        if isinstance(key, str) and key.strip():
            rkey = _key(key)
        elif ep is not None:
            if url.removesuffix('/models') != ep['base_url'].removesuffix('/models'):
                raise SettingsError('接口地址已变更，请填写该地址的 API Key 后再拉取。')
            with self.env_lock:
                rkey = (self._env_values().get(ep['key_env']) or '').strip()
        else:
            rkey = ''
        if not rkey:
            raise SettingsError('这个接口还没有填写 API Key，请先填写后再拉取。')
        try:
            resp = httpx.get(url.removesuffix('/models') + '/models', timeout=timeout, follow_redirects=False,
                             headers={'Authorization': f'Bearer {rkey}', 'x-goog-api-key': rkey, 'Accept': 'application/json'})
        except httpx.TimeoutException:
            raise SettingsError('拉取模型列表超时，请检查网络或中转站地址。') from None
        except httpx.HTTPError:
            raise SettingsError('连不上这个中转站接口，请检查网络和地址。') from None
        code = resp.status_code
        if 300 <= code < 400:
            raise SettingsError('接口返回了重定向，请检查接口地址是否完整（例如是否含 /v1）。')
        if code in (401, 403):
            raise SettingsError(f'接口鉴权失败（HTTP {code}），请检查 API Key。')
        if code in (404, 405):
            raise SettingsError(f'这个中转站不支持 /models 列表接口（HTTP {code}），请手动填写模型名。')
        if code >= 400:
            raise SettingsError(f'拉取模型列表失败（HTTP {code}）。')
        try:
            payload = resp.json()
        except ValueError:
            raise SettingsError('接口返回的模型列表不是有效 JSON，请手动填写模型名。') from None
        raw = (payload.get('data') if isinstance(payload, dict) and isinstance(payload.get('data'), list)
               else payload.get('models') if isinstance(payload, dict) and isinstance(payload.get('models'), list)
               else payload if isinstance(payload, list) else None)
        if raw is None:
            raise SettingsError('接口返回的模型列表格式无法识别，请手动填写模型名。')
        seen, models = set(), []
        for entry in raw:
            mid = (entry.strip() if isinstance(entry, str) else
                   str(entry.get('id') or entry.get('name') or '').strip().removeprefix('models/') if isinstance(entry, dict) else '')
            if not mid or len(mid) > 200 or any(ord(c) < 32 for c in mid) or mid in seen:
                continue
            seen.add(mid)
            item = {'id': mid}
            if isinstance(entry, dict):
                if isinstance(own := entry.get('owned_by'), str) and 0 < len(own := own.strip()) <= 60:
                    item['owned_by'] = own
                out = entry.get('max_output_tokens') or entry.get('outputTokenLimit')
                lim = entry.get('max_input_tokens') or entry.get('inputTokenLimit')
                if type(out) is int and 0 < out <= MAX_OUTPUT_TOKENS:
                    item['max_output_tokens'] = out
                if lim is None and type(win := entry.get('context_window')) is int and type(out) is int and 0 < out < win:
                    lim = win - out
                if type(lim) is int and 4096 <= lim <= MAX_OUTPUT_TOKENS:
                    item['max_input_tokens'] = lim
            models.append(item)
            if len(models) >= 500:
                break
        if not models:
            raise SettingsError('接口没有返回可用模型，请手动填写模型名。')
        return sorted(models, key=lambda m: m['id'].casefold())
