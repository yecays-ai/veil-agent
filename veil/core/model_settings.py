"""Per-character model catalog, protocol/capability declarations, role routing, and .env key storage."""
import base64
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import threading
from contextlib import contextmanager, suppress
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path

from veil.core.agent_types import CHAT_MODEL_SLOT, RequestNotSent, format_cny
from veil.core.chatgpt_plan import PLAN_PROTOCOL, PLAN_URL
from veil.core.facts import native_token_limits
from veil.core.runtime_env import env_file, exclusive_file_lock
from veil.paths import atomic_write_bytes, snapshot_base64, sync_directory

BUILTIN_PREFIX = 'builtin:'
OPTIONAL_ROLES = ('delegate', 'image_gen', 'translation')
ROLES = (CHAT_MODEL_SLOT, 'autonomy', 'dream', 'glance', *OPTIONAL_ROLES)
PROTOCOLS = ('openai', 'gemini_native')
INPUT_MODALITIES = ('text', 'image', 'audio', 'pdf', 'video')
PROTOCOL_FIELDS = ('requires_user_wake',)
FOLLOW_CHAT = 'follow-chat'
ROLE_LABELS = {CHAT_MODEL_SLOT: '聊天', 'autonomy': '自主活动', 'dream': 'Dream',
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


def is_subscription_route(provider):
    return isinstance(provider, dict) and (provider.get('billing') == 'subscription' or provider.get('protocol') == PLAN_PROTOCOL)


def _token_prices(row, *, builtin=False):
    ik, ck, ok = TOKEN_PRICES
    labels = {k: k for k in TOKEN_PRICES} if builtin else TOKEN_PRICES
    entered = _decimal(row.get(ik), labels[ik], maximum=Decimal(10000))
    output = _decimal(row.get(ok), labels[ok], maximum=Decimal(10000))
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


def _valid_output(value):
    return type(value) is int and 1 <= value <= MAX_OUTPUT_TOKENS


def _validate_options(value):
    if not isinstance(value, dict) or set(value) - REQUEST_FIELDS:
        raise SettingsError('高级参数包含不支持的字段。')
    for k, hi in (('temperature', 2), ('top_p', 1)):
        if k in value and (type(value[k]) not in (int, float) or not math.isfinite(value[k]) or not 0 <= value[k] <= hi):
            raise SettingsError(f'{k} 超出范围。')
    if 'max_tokens' in value and not _valid_output(value['max_tokens']):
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


def _protocol_overrides(item):
    fields = {k: item[k] for k in PROTOCOL_FIELDS if k in item}
    if any(type(value) is not bool for value in fields.values()):
        raise SettingsError('系统唤醒边界必须是布尔值。')
    return fields


def _model_fields(item, *, builtin=False, plan=False):
    billing = 'subscription' if plan else item.get('billing')
    if builtin and billing not in ('tokens', 'subscription'):
        raise SettingsError('内置模型计费方式要选“按 token”或“订阅额度”。')
    if billing not in ('call', 'tokens', 'subscription'):
        raise SettingsError('计费方式要选“按次”、“按 token”或“订阅额度”。')
    name = _text(item.get('model'), '内置模型名' if builtin else '模型名', 200)
    fields = {'model': item['model'] if builtin else name, 'billing': billing}
    if billing == 'call':
        fields['cny_per_call'] = str(_decimal(item.get('cny_per_call'), '每次价格', maximum=Decimal(100)))
    elif billing == 'tokens':
        fields.update({k: str(v) for k, v in _token_prices(item, builtin=builtin).items()})

    limit = item.get('max_input_tokens', DEFAULT_MAX_INPUT)
    if not builtin:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise SettingsError('最长输入要填整数。') from None
    if type(limit) is not int or not 4096 <= limit <= MAX_OUTPUT_TOKENS:
        raise SettingsError('最长输入要在 4096 到 2000000 tokens 之间。')
    fields['max_input_tokens'] = limit
    reasoning = item.get('reasoning_field', '')
    protocol = item.get('protocol', 'openai')
    if not builtin:
        reasoning, protocol = str(reasoning or '').strip(), protocol or 'openai'
    if reasoning not in ('', 'reasoning_content', 'reasoning'):
        raise SettingsError('推理字段只能是 reasoning_content 或 reasoning。')
    if builtin or reasoning:
        fields['reasoning_field'] = reasoning
    if not plan and protocol not in PROTOCOLS:
        raise SettingsError('不支持该模型协议。')
    if builtin or plan or protocol != 'openai':
        fields['protocol'] = PLAN_PROTOCOL if plan else protocol
    modalities = ['text', 'image'] if plan else item.get('input_modalities')
    if modalities is not None or (builtin and 'input_modalities' in item):
        if (not isinstance(modalities, list) or 'text' not in modalities or any(m not in INPUT_MODALITIES for m in modalities)
                or (builtin and len(set(modalities)) != len(modalities))):
            raise SettingsError('输入能力只能包含 text、image、audio、pdf、video，且必须包含 text。')
        fields['input_modalities'] = list(dict.fromkeys(modalities))
    fields.update(_protocol_overrides(item))
    return fields


def _fetched_models(response):
    code = response.status_code
    if 300 <= code < 400:
        raise SettingsError('接口返回了重定向，请检查接口地址是否完整（例如是否含 /v1）。')
    if code in (401, 403):
        raise SettingsError(f'接口鉴权失败（HTTP {code}），请检查 API Key。')
    if code in (404, 405):
        raise SettingsError(f'这个中转站不支持 /models 列表接口（HTTP {code}），请手动填写模型名。')
    if code >= 400:
        raise SettingsError(f'拉取模型列表失败（HTTP {code}）。')
    try:
        raw = response.json()
    except ValueError:
        raise SettingsError('接口返回的模型列表不是有效 JSON，请手动填写模型名。') from None
    if isinstance(raw, dict):
        raw = raw.get('data') if isinstance(raw.get('data'), list) else raw.get('models')
    if not isinstance(raw, list):
        raise SettingsError('接口返回的模型列表格式无法识别，请手动填写模型名。')
    models = {}
    for entry in raw:
        fields = entry if isinstance(entry, dict) else {}
        mid = (entry.strip() if isinstance(entry, str)
               else str(fields.get('id') or fields.get('name') or '').strip().removeprefix('models/'))
        if not mid or len(mid) > 200 or any(ord(c) < 32 for c in mid) or mid in models:
            continue
        item = models[mid] = {'id': mid}
        owner = fields.get('owned_by')
        if isinstance(owner, str) and 0 < len(owner.strip()) <= 60:
            item['owned_by'] = owner.strip()
        out = fields.get('max_output_tokens') or fields.get('outputTokenLimit')
        limit = fields.get('max_input_tokens') or fields.get('inputTokenLimit')
        if _valid_output(out):
            item['max_output_tokens'] = out
        window = fields.get('context_window')
        if limit is None and type(window) is int and type(out) is int and 0 < out < window:
            limit = window - out
        if type(limit) is int and 4096 <= limit <= MAX_OUTPUT_TOKENS:
            item['max_input_tokens'] = limit
        if len(models) == 500:
            break
    if not models:
        raise SettingsError('接口没有返回可用模型，请手动填写模型名。')
    return sorted(models.values(), key=lambda m: m['id'].casefold())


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
        p, data = dict(cfg.provider), {}
        ceiling = True
    else:
        models._require_ready()
        rev, data = models.revision, models.data
        mid, p = models._resolve(data, role)
        if not p:
            raise SettingsError('请先在模型设置里选择可用的模型。')
        follow = role == 'dream' and models._selected(data, role) == FOLLOW_CHAT
        options = request_options_for(p, data, CHAT_MODEL_SLOT if follow else role)
        p.update(_request_options=options, _settings_revision=rev)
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
    limit, _ = output_capacity(p, data, role, False if chat_limit else None)
    default = default or p['max_input_tokens']
    output = min(default, limit) if ceiling and limit else limit or default
    if models is None:
        return replace(cfg, provider=p, max_output_tokens=output)
    if models.blocked or models.revision != rev or models.data is not data:
        raise SettingsError('准备模型请求时设置已变更，本次未发送。')
    return replace(cfg, provider=p, provider_name=_provider_name(mid, p), max_output_tokens=output)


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


class ModelSettings:
    def __init__(self, root, character_id, builtins, default_name):
        self.root, self.env_path = Path(root), env_file(Path(root))
        self.path = self.root / 'data' / character_id / 'models.json'
        self.journal = self.root / f'.env.models-{character_id}.pending'
        self.env_stage = self.root / f'.env.models-{character_id}.stage'
        self.builtins, self.default = dict(builtins), BUILTIN_PREFIX + default_name
        self.lock, self.env_lock, self.lock_path = threading.RLock(), _ENV_LOCK, self.path.with_name('models.json.lock')
        self.blocked, self.revision, self._source_bytes = False, 0, None
        with self._exclusive('init'):
            self._load()

    @contextmanager
    def _exclusive(self, operation):
        with self.env_lock, self.lock, exclusive_file_lock(self.lock_path):
            if operation == 'init' or self.blocked or self.journal.exists():
                if operation == 'use':
                    raise SettingsError('模型设置保存未完成；请重启恢复后再切换。')
                self._recover()
                if operation == 'save':
                    self._source_bytes = self._current_bytes()
            if operation in ('save', 'use') and self._current_bytes() != self._source_bytes:
                raise SettingsConflict('模型配置已被另一个进程修改；请核对最新设置后重试。')
            yield

    def _current_bytes(self):
        return self.path.read_bytes() if self.path.exists() else None

    def _load(self):
        try:
            source = self._current_bytes()
            raw = {} if source is None else json.loads(source.decode('utf-8'))
        except (OSError, ValueError):
            raise SettingsError('模型配置 models.json 无法读取或解析；原文件已保留，请修复后重启。') from None
        if not isinstance(raw, dict):
            raise SettingsError('模型配置 models.json 顶层必须是对象；原文件已保留。')
        self.data, self._source_bytes = self._clean(raw), source

    def configuration_revision(self):
        return hashlib.sha256(self._source_bytes or b'').hexdigest()

    def _publish(self, data):
        self.data, self._source_bytes, self.revision = data, self._current_bytes(), self.revision + 1

    def reload(self):
        with self._exclusive('reload'):
            self._load()
            self.revision += 1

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
            with suppress(OSError):
                self.env_stage.unlink(missing_ok=True)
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
        data.update(self._settings_options(raw))
        data['authorized_models'] = self._authorized_models(data, raw.get('authorized_models', []))
        profiles = raw.get('route_request_options', {})
        if not isinstance(profiles, dict) or any(r not in ROLES or not isinstance(v, dict) for r, v in profiles.items()):
            raise SettingsError('模型专属请求参数格式无效。')
        data['route_request_options'] = {}
        for role, routes in profiles.items():
            scoped = data['route_request_options'][role] = {}
            for key, options in routes.items():
                try:
                    parts = json.loads(key)
                    if not isinstance(parts, list) or len(parts) != 4:
                        raise ValueError
                except (TypeError, ValueError):
                    raise SettingsError('专属请求参数的路由键格式无效。') from None
                scoped[key] = {k: v for k, v in _validate_options(options).items() if k in ROUTE_REQUEST_FIELDS}
        return data

    def _settings_options(self, fields):
        generic = fields.get('request_options', {})
        if not isinstance(generic, dict) or generic.keys() - set(ROLES):
            raise SettingsError('高级参数用途无效。')
        generic = {r: o for r, v in generic.items() if (o := _validate_options(v))}
        if any(set(values) & ROUTE_REQUEST_FIELDS for values in generic.values()):
            raise SettingsError('通用请求参数不能包含模型专属字段。')
        presets = fields.get('presets', {})
        if (not isinstance(presets, dict) or len(presets) > 12
                or any(not isinstance(n, str) or not re.fullmatch(r'[\w\u4e00-\u9fff -]{1,40}', n) for n in presets)):
            raise SettingsError('预设格式或名称无效。')
        limits = fields.get('output_limits', {})
        if not isinstance(limits, dict) or limits.keys() - {'chat', 'tools'} or not all(map(_valid_output, limits.values())):
            raise SettingsError('输出上限必须在 1 到 2000000 tokens 之间。')
        return {'request_options': generic, 'presets': {n: _validate_options(v) for n, v in presets.items()},
                'builtin_overrides': self._builtin_overrides(fields.get('builtin_overrides', {})), 'output_limits': dict(limits)}

    def _authorized_models(self, data, raw):
        if raw is None:
            return []
        if not isinstance(raw, list) or any(not isinstance(i, str) or self._provider(data, i) is None for i in raw):
            raise SettingsError('授权候选模型不存在或无效；原文件已保留。')
        return list(dict.fromkeys(raw))

    def output_for(self, provider, role=CHAT_MODEL_SLOT):
        defaults = self.effective_output_limits()
        return (output_capacity(provider, self.data, role, False)[0] or defaults['chat'],
                output_capacity(provider, self.data, role, True)[0] or defaults['tools'])

    def effective_output_limits(self):
        return {**getattr(self, 'output_defaults', {'chat': 1024, 'tools': 1024}), **self.data['output_limits']}

    def _builtin_overrides(self, raw):
        allowed = {'model', 'base_url', 'thinking', 'max_input_tokens', 'max_output_tokens', 'billing',
                   'reasoning_field', 'input_modalities', 'protocol', *TOKEN_PRICES, *PROTOCOL_FIELDS}
        if not isinstance(raw, dict) or set(raw) - set(self.builtins):
            raise SettingsError('内置模型配置无效。')
        result = {}
        for name, value in raw.items():
            if not isinstance(value, dict) or set(value) - allowed:
                raise SettingsError('内置模型字段无效。')
            merged = {'billing': 'tokens', **self.builtins[name], **value}
            fields = _model_fields(merged, builtin=True)
            fields['base_url'] = _base_url(merged['base_url'])
            if merged.get('thinking', 'enabled') not in ('enabled', 'disabled'):
                raise SettingsError('思考模式无效。')
            if 'max_output_tokens' in value and not _valid_output(value['max_output_tokens']):
                raise SettingsError('内置模型输出上限必须在 1 到 2000000 tokens 之间。')
            fields.update({k: value[k] for k in ('thinking', 'max_output_tokens') if k in value})
            result[name] = {k: fields[k] for k in value if k in fields}
        return result

    def _resolve(self, data, role):
        mid = self._selected(data, role)
        if mid == FOLLOW_CHAT or (role == 'delegate' and mid is None):
            mid = self._selected(data, CHAT_MODEL_SLOT)
        provider = self._provider(data, mid, role)
        return (mid, provider) if provider else (None, {})

    def _store_options(self, item):
        if (not isinstance(item, dict) or set(item) != {'role', 'model', 'previous', 'values'} or item['role'] not in ROLES):
            raise SettingsError('场景参数格式无效。')
        role = item['role']
        mid, active = self._resolve(self.data, role)
        if item['model'] != mid or item['previous'] != request_options_for(active, self.data, role):
            raise SettingsConflict('该场景的模型或参数已变更，请核对后重试。')
        values = _validate_options(item['values'])
        generic = dict(self.data['request_options'])
        profiles = dict(self.data['route_request_options'])
        if active.get('protocol') == PLAN_PROTOCOL:
            if set(values) - {'reasoning_effort'}:
                raise SettingsError('ChatGPT 订阅仅支持设置推理强度 reasoning_effort，无法指定输出上限。')
            values.update(generic.get(role, {}))
        basic = {k: v for k, v in values.items() if k not in ROUTE_REQUEST_FIELDS}
        scoped = {k: v for k, v in values.items() if k in ROUTE_REQUEST_FIELDS}
        route = _route_key(active)
        if scoped and not route:
            raise SettingsError('请先保存模型选择，再设置该模型的专属请求参数。')
        by_route = dict(profiles.get(role, {}))
        for target, key, options in ((generic, role, basic), (by_route, route, scoped), (profiles, role, by_route)):
            if options:
                target[key] = options
            else:
                target.pop(key, None)
        data = {**self.data, 'request_options': generic, 'route_request_options': profiles}
        self._save_files(data)
        return self.public()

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
            mid = item.get('id')
            if not (isinstance(mid, str) and ID_PATTERN.fullmatch(mid) and mid[0] == 'm'):
                mid = 'm' + secrets.token_hex(3)
            if mid in models:
                raise SettingsError('两个模型不能使用相同 ID。')
            if not (endpoint := endpoints.get(item.get('endpoint'))):
                raise SettingsError('模型要选一个接口。')
            model = _model_fields(item, plan=endpoint.get('auth') == PLAN_PROTOCOL)
            model.update(id=mid, endpoint=endpoint['id'], thinking=item.get('thinking', True) is not False,
                         label=_text(item['label'], '显示名', 40) if str(item.get('label') or '').strip() else '')
            if endpoint['id'] not in changed_urls and _valid_output(item.get('provider_output_tokens')):
                model['provider_output_tokens'] = item['provider_output_tokens']
            models[mid] = model
        return list(endpoints.values()), list(models.values()), keys

    @staticmethod
    def _limits(raw):
        daily = _decimal(raw.get('daily_cny', DEFAULT_DAILY), '每天上限', maximum=MAX_DAILY_CAP)
        monthly = _decimal(raw.get('monthly_cny', DEFAULT_MONTHLY), '每月上限', maximum=Decimal(30000))
        if monthly < daily:
            raise SettingsError('每月上限不能比每天上限小。')
        return {'daily_cny': str(daily), 'monthly_cny': str(monthly)}

    def _provider(self, data, model_id, role=None):
        if not isinstance(model_id, str):
            return None
        if model_id.startswith(BUILTIN_PREFIX):
            name = model_id[len(BUILTIN_PREFIX):]
            if (base := self.builtins.get(name)) is None:
                return None
            p = {'protocol': 'openai', 'billing': 'tokens', **base, **data.get('builtin_overrides', {}).get(name, {})}
        else:
            model = next((m for m in data['models'] if m['id'] == model_id), None)
            ep = model and next((e for e in data['endpoints'] if e['id'] == model['endpoint']), None)
            if not ep:
                return None
            p = {k: v for k, v in model.items() if k not in ('id', 'endpoint')}
            p.update(base_url=ep['base_url'], api_key_env=ep['key_env'], endpoint_name=ep['name'],
                     protocol=model.get('protocol', 'openai'), label=model['label'] or model['model'],
                     thinking='enabled' if model['thinking'] else 'disabled')
            if model['billing'] == 'call':
                p['cny_per_call'] = Decimal(model['cny_per_call'])
        if role == 'image_gen' and p['protocol'] == PLAN_PROTOCOL:
            return None
        if is_subscription_route(p) or p['billing'] == 'call':
            p.update(dict.fromkeys(TOKEN_PRICES, Decimal(0)))
        else:
            p.update({k: Decimal(p[k]) for k in TOKEN_PRICES})
        return p

    def _choice_ok(self, data, role, model_id):
        if role in ('glance', 'autonomy', 'dream') and model_id == FOLLOW_CHAT:
            return True
        return self._provider(data, model_id, role) is not None

    def selected(self, role):
        with self.lock:
            return self._selected(self.data, role)

    def _selected(self, data, role):
        if role not in ROLES:
            raise SettingsError('不认识的用途。')
        default = None if role in OPTIONAL_ROLES else FOLLOW_CHAT
        return data['use'].get(role, self.default if role == CHAT_MODEL_SLOT else default)

    def chosen(self, role):
        if choice := self.startup_choice(role):
            return choice
        if role == 'image_gen':
            raise SettingsError('尚未配置可选生图模型。')
        raise SettingsError(f'还没有可用的{ROLE_LABELS[role]}模型；请先在模型设置里选择。')

    def _require_ready(self):
        if self.blocked:
            raise SettingsError('模型设置保存未完成；已停止模型请求，请重启恢复。')

    def startup_choice(self, role):
        with self.lock:
            self._require_ready()
            mid, p = self._resolve(self.data, role)
            if mid:
                return mid, _provider_name(mid, p), p

    def primary_id(self, role=CHAT_MODEL_SLOT):
        with self.lock:
            return self._resolve(self.data, role)[0]

    def _authorized_provider(self, role, mid, primary, provider):
        if not primary:
            return None
        if mid == primary:
            return provider
        if mid not in self.data['authorized_models']:
            return None
        candidate = self._provider(self.data, mid, role)
        if not is_subscription_route(provider) or is_subscription_route(candidate):
            return candidate

    def is_authorized(self, model_id, *, role=CHAT_MODEL_SLOT):
        with self.lock:
            if self.blocked:
                return False
            return self._authorized_provider(role, model_id, *self._resolve(self.data, role)) is not None

    def authorized_candidates(self, role=CHAT_MODEL_SLOT):
        with self.env_lock, self.lock:
            self._require_ready()
            primary, provider = self._resolve(self.data, role)
            env, items = self._env_values(), []
            for mid in dict.fromkeys([primary, *self.data['authorized_models']]):
                p = self._authorized_provider(role, mid, primary, provider)
                if not p:
                    continue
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
                return next((c for c in candidates if c['id'] == preferred), candidates[0])
            return candidates[0]

    def limits(self):
        lim = self.data['limits']
        return (Decimal(lim['daily_cny']), Decimal(lim['monthly_cny'])) if lim else (DEFAULT_DAILY, DEFAULT_MONTHLY)

    def _public_limits(self):
        daily, monthly = self.limits()
        return {'daily_cny': format_cny(daily), 'monthly_cny': format_cny(monthly)}

    def public(self):
        with self.lock:
            self._require_ready()
            env = self._env_values()
            endpoints = [{**{k: e[k] for k in ('id', 'name', 'base_url', 'auth') if k in e},
                          'key_set': self._key_available({'protocol': e.get('auth'), 'api_key_env': e['key_env']}, env)}
                         for e in self.data['endpoints']]
            models = []
            for name, base in self.builtins.items():
                eff = self._provider(self.data, BUILTIN_PREFIX + name)
                models.append({
                    'id': BUILTIN_PREFIX + name, 'builtin': True, 'label': f'{base.get("label", name)}（内置）',
                    'kind': base.get('kind'), 'model': eff['model'], 'base_url': eff['base_url'],
                    'api_key_env': base['api_key_env'], 'protocol': eff.get('protocol', 'openai'), 'billing': eff['billing'],
                    'thinking': eff.get('thinking', 'enabled'), 'max_input_tokens': eff['max_input_tokens'],
                    'max_output_tokens': eff.get('max_output_tokens'), 'reasoning_field': eff.get('reasoning_field', ''),
                    **_protocol_overrides(eff), 'input_modalities': eff.get('input_modalities'),
                    **{k: str(eff[k]) for k in TOKEN_PRICES if eff['billing'] == 'tokens'}, 'overridden': name in self.data['builtin_overrides'],
                    'endpoint_name': name, 'key_set': bool((env.get(base['api_key_env']) or '').strip()),
                })
            ep_map = {e['id']: e for e in endpoints}
            models.extend({**m, 'builtin': False, 'protocol': m.get('protocol', 'openai'),
                           'endpoint_name': ep_map[m['endpoint']]['name'],
                           'key_set': ep_map[m['endpoint']]['key_set']} for m in self.data['models'])
            use, options = {}, {}
            for role in ROLES:
                mid, provider = self._resolve(self.data, role)
                use[role] = mid if role == CHAT_MODEL_SLOT else self._selected(self.data, role)
                if values := request_options_for(provider, self.data, role):
                    options[role] = values
            return {'revision': self.configuration_revision(), 'endpoints': endpoints, 'models': models, 'use': use,
                    'use_explicit': {r: r in self.data['use'] for r in ROLES},
                    'request_options': options, 'presets': self.data['presets'],
                    'builtin_overrides': self.data['builtin_overrides'], 'output_limits': self.effective_output_limits(),
                    'authorized_models': list(self.data['authorized_models']),
                    'limits': self._public_limits()}

    def save(self, payload, *, busy=False):
        if not isinstance(payload, dict):
            raise SettingsError('设置格式不对。')
        if payload.keys() & {'request_options', 'request_parameters', 'use', 'authorized_models'}:
            raise SettingsError('请刷新设置页，使用当前设置入口。')
        endpoints_in, models_in = payload.get('endpoints') or [], payload.get('models') or []
        if not isinstance(endpoints_in, list) or not isinstance(models_in, list) or len(endpoints_in) > MAX_ENDPOINTS or len(models_in) > MAX_MODELS:
            raise SettingsError('接口或模型太多了。')
        with self._exclusive('save'):
            if 'revision' in payload and payload['revision'] != self.configuration_revision():
                raise SettingsConflict('模型配置已更新，请核对后重试。')
            if 'previous_limits' in payload and payload['previous_limits'] != self._public_limits():
                raise SettingsConflict('预算上限已更新，请重新打开核对后再保存。')
            if 'role_options' in payload:
                if set(payload) != {'role_options'}:
                    raise SettingsError('场景参数格式无效。')
                return self._store_options(payload['role_options'])
            if 'fallback' in payload:
                item = payload['fallback']
                if (set(payload) != {'fallback'} or not isinstance(item, dict) or set(item) != {'id', 'enabled'}
                        or not isinstance(item['id'], str) or type(item['enabled']) is not bool):
                    raise SettingsError('备用模型设置无效。')
                selected = dict.fromkeys(self.data['authorized_models'])
                if item['enabled']:
                    selected[item['id']] = None
                else:
                    selected.pop(item['id'], None)
                data = {**self.data, 'authorized_models': self._authorized_models(self.data, list(selected))}
                self._save_files(data)
                return self.public()
            if 'endpoints' in payload or 'models' in payload:
                endpoints, models, new_keys = self._catalog(endpoints_in, models_in, current=self.data)
            else:
                endpoints, models, new_keys = self.data['endpoints'], self.data['models'], {}
            limits = self._limits(payload.get('limits') or {}) if 'limits' in payload else dict(self.data['limits'])
            options = self._settings_options({**self.data, **payload})
            if busy and (options['builtin_overrides'] != self.data['builtin_overrides']
                         or options['output_limits'] not in (self.data['output_limits'], self.effective_output_limits())):
                raise SettingsError('正在运行模型请求，请结束后再修改输出上限。')
            bkeys = payload.get('builtin_keys', {})
            if not isinstance(bkeys, dict) or set(bkeys) - set(self.builtins) or any(not isinstance(k, str) for k in bkeys.values()):
                raise SettingsError('内置模型密钥设置无效。')
            for name, key in bkeys.items():
                new_keys[self.builtins[name]['api_key_env']] = _key(key)
            data = {**self.data, **options, 'endpoints': endpoints, 'models': models, 'use': {}, 'limits': limits}
            data['authorized_models'] = [m for m in self.data['authorized_models'] if self._provider(data, m) is not None]
            for role, mid in self.data['use'].items():
                if self._choice_ok(data, role, mid):
                    data['use'][role] = mid
                elif role == 'dream':
                    raise SettingsError('请先切换 Dream 模型再移除当前模型。')
            for role in ROLES:
                old, previous = self._resolve(self.data, role)
                if (is_subscription_route(previous)
                        and (self._provider(data, old) is None or previous.get('protocol') == PLAN_PROTOCOL)
                        and (fallback := self._resolve(data, role)[1]) and not is_subscription_route(fallback)):
                    raise SettingsError(f'请先在场景分配中切换{ROLE_LABELS[role]}模型，再删除当前订阅，以免自动切到按量付费接口。')
            ep_ids = {e['id'] for e in endpoints}
            removed = [e['key_env'] for e in self.data['endpoints'] if e['id'] not in ep_ids and e.get('auth') != PLAN_PROTOCOL]
            self._save_files(data, new_keys, removed)
            return self.public()

    def _save_files(self, data, new_keys=None, removed=()):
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
        with suppress(OSError):
            self.journal.unlink()
            sync_directory(self.journal.parent)

    def use(self, role, model_id):
        if role not in ROLES:
            raise SettingsError('不认识的用途。')
        with self._exclusive('use'):
            use = dict(self.data['use'])
            clear = (role in OPTIONAL_ROLES and model_id in (None, '')) or (role in ('autonomy', 'dream') and model_id == FOLLOW_CHAT)
            if clear:
                use.pop(role, None)
            elif not self._choice_ok(self.data, role, model_id):
                raise SettingsError('这个模型已经不在列表里了。')
            else:
                use[role] = model_id
            self._save_files({**self.data, 'use': use})
            choice = None if clear else self.startup_choice(role)
            return choice or (None, None, None)

    def _write(self, data):
        atomic_write_bytes(self.path, (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))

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
        selected = endpoint_id.strip() if isinstance(endpoint_id, str) else ''
        with self.env_lock, self.lock:
            endpoint = next((e for e in self.data['endpoints'] if e['id'] == selected), {})
            if selected and not endpoint:
                raise SettingsError('选中的接口不存在，请刷新模型设置后重试。')
            plan = endpoint.get('auth') == PLAN_PROTOCOL
            if plan:
                if key or (base_url and _base_url(base_url) != PLAN_URL):
                    raise SettingsError('ChatGPT 订阅只允许官方地址，不能提供 API Key。')
            else:
                saved = endpoint.get('base_url', '').removesuffix('/models')
                url = _base_url(base_url).removesuffix('/models') if isinstance(base_url, str) and base_url.strip() else saved
                if not url:
                    raise SettingsError('请先填写接口地址。')
                if isinstance(key, str) and key.strip():
                    key = _key(key)
                elif saved and saved != url:
                    raise SettingsError('接口地址已变更，请填写该地址的 API Key 后再拉取。')
                else:
                    key = (self._env_values().get(endpoint['key_env']) or '').strip() if saved else ''
                if not key:
                    raise SettingsError('这个接口还没有填写 API Key，请先填写后再拉取。')
        if plan:
            from veil.core.chatgpt_plan import PlanError, models
            try:
                return [{'id': slug, 'display_name': display} for slug, display in models(self.root)]
            except PlanError as exc:
                raise SettingsError(str(exc)) from exc
        headers = {'Authorization': f'Bearer {key}', 'x-goog-api-key': key, 'Accept': 'application/json'}
        try:
            response = httpx.get(url + '/models', timeout=timeout, follow_redirects=False, headers=headers)
        except httpx.TimeoutException:
            raise SettingsError('拉取模型列表超时，请检查网络或中转站地址。') from None
        except httpx.HTTPError:
            raise SettingsError('连不上这个中转站接口，请检查网络和地址。') from None
        return _fetched_models(response)
