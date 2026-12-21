"""Ticket 134: Lan's own model list, kept on her computer.

Endpoints (name, address, key) and models (name, price, thinking) live in
data/<character>/models.json; keys go only into the project .env. Roles pick models
for chat, delegated work, autonomous activity, glance, and background work. The providers written in
character.toml stay available as built-in models and are the defaults.
"""
import json
import math
import os
import re
import secrets
import base64
import shutil
import stat
import threading
from decimal import Decimal, InvalidOperation
from pathlib import Path
from dataclasses import replace
from veil.core.runtime_env import env_file
from veil.core.agent_types import RequestNotSent, format_cny
from veil.core.facts import native_token_limits
from veil.core.runtime_env import exclusive_file_lock
from veil.paths import atomic_write_bytes, snapshot_base64, sync_directory

BUILTIN_PREFIX = 'builtin:'
ROLES = ('peter', 'autonomy', 'background', 'glance', 'delegate')
GLANCE_DEFAULT_MODEL = 'grok-4.6'
FOLLOW_CHAT = 'follow-chat'  # glance only: use whatever Peter's chat model is
ROLE_LABELS = {'peter': '聊天', 'autonomy': '自主活动', 'background': '记忆后台',
               'glance': '瞄一眼', 'delegate': '委派任务'}

DEFAULT_DAILY = Decimal('10')
DEFAULT_MONTHLY = Decimal('300')
MAX_DAILY_CAP = Decimal(1000)
DEFAULT_MAX_INPUT = 32768
MAX_OUTPUT_TOKENS = 2_000_000
BASIC_REQUEST_FIELDS = frozenset({'temperature', 'top_p', 'max_tokens', 'reasoning_effort'})
ROUTE_REQUEST_FIELDS = (BASIC_REQUEST_FIELDS - {'max_tokens'}) | {'extra_body', 'extra_headers'}
REQUEST_FIELDS = BASIC_REQUEST_FIELDS | ROUTE_REQUEST_FIELDS
PROTECTED_BODY = frozenset({'model', 'messages', 'tools', 'tool_choice', 'stream', 'max_tokens',
                            'response_format', 'api_key', 'authorization', 'n'})
MAX_ENDPOINTS = 20
MAX_MODELS = 60
ID_PATTERN = re.compile(r'[em][0-9a-f]{6}')
_ENV_LOCK = threading.RLock()


class SettingsError(ValueError):
    """A change Lan made on the settings page that cannot be saved; the text is shown to her."""


def _validate_extra(body, *, nested=False):
    if isinstance(body, list):
        for value in body:
            _validate_extra(value, nested=True)
    elif isinstance(body, dict):
        for key, value in body.items():
            if key in ('budget_tokens', 'thinking_budget_tokens', 'max_completion_tokens'):
                if type(value) is not int or value <= 0:
                    raise SettingsError('Token 参数必须为正整数。')
            elif (not isinstance(key, str) or (not nested and key.casefold() in PROTECTED_BODY)
                  or re.search(r'key|token|secret|password|authorization|cookie', key, re.I)):
                raise SettingsError('自定义请求体包含保留字段或凭据字段。')
            _validate_extra(value, nested=True)


def _route_key(provider):
    if provider:
        return json.dumps([provider.get('api_key_env'), (provider.get('base_url') or '').rstrip('/'),
                           provider.get('model')], ensure_ascii=False, separators=(',', ':'))
    return None


def request_options_for(provider, data, role):
    generic = data.get('request_options', {}).get(role, {})
    scoped = data.get('route_request_options', {}).get(role, {}).get(_route_key(provider), {})
    return {**generic, **scoped}


def output_capacity(provider, data, role, tool_turn):
    key = 'tools' if tool_turn else 'chat'
    options = provider.get('_request_options')
    if options is None:
        options = request_options_for(provider, data, role)
    native_output, native_window = native_token_limits(provider)
    caps = (data.get('output_limits', {}).get(key), provider.get('max_output_tokens'),
            provider.get('provider_output_tokens'), options.get('max_tokens'),
            options.get('extra_body', {}).get('max_completion_tokens'), native_output)
    return min(filter(None, caps), default=None), native_window


def request_config(cfg, role, default, *, ceiling=False):
    # ModelSettings replaces data on save. Read one generation without blocking a recall worker.
    models = getattr(cfg, 'models', None)
    if models is None:
        provider = dict(cfg.provider)
        limit, _ = output_capacity(provider, {}, role, False)
        return replace(cfg, provider=provider, max_output_tokens=min(default, limit) if limit else default)
    if models.blocked:
        raise SettingsError('模型设置保存未完成；已停止模型请求，请重启恢复。')
    revision = models.revision
    data = models.data
    model_id = models._effective_id(data, role)
    provider = models._provider(data, model_id)
    if not provider:
        raise SettingsError('请先在模型设置里选择可用的模型。')
    name = model_id.removeprefix(BUILTIN_PREFIX) if model_id.startswith(BUILTIN_PREFIX) else provider['endpoint_name']
    provider['_request_options'] = request_options_for(provider, data, role)
    provider['_settings_revision'] = revision
    limit, _ = output_capacity(provider, data, role, False)
    if models.blocked or models.revision != revision or models.data is not data:
        raise SettingsError('准备模型请求时设置已变更，本次未发送。')
    return replace(cfg, provider=provider, provider_name=name,
                   max_output_tokens=(min(default, limit) if ceiling else limit) if limit else default)


def read_request_key(root, models, provider):
    """Read a key only while its provider snapshot still matches published settings."""
    from dotenv import dotenv_values

    revision = provider.get('_settings_revision')
    def current():
        return revision is None or (models is not None and not models.blocked
                                    and models.revision == revision and not models.journal.exists())

    if not current():
        raise RequestNotSent('模型接口设置正在更新，本次未发送。')
    values = dotenv_values(env_file(root), interpolate=False, encoding='utf-8-sig')
    if not current():
        raise RequestNotSent('模型接口设置正在更新，本次未发送。')
    return (values.get(provider['api_key_env']) or '').strip()


def basic_request_update(payload):
    item = payload.get('request_parameters')
    if (set(payload) != {'request_parameters'} or not isinstance(item, dict)
            or set(item) != {'role', 'values'} or item['role'] not in ROLES
            or not isinstance(item['values'], dict) or set(item['values']) - BASIC_REQUEST_FIELDS):
        raise SettingsError('高级参数格式无效。')
    return item['role'], item['values']


def _decimal(value, label, *, allow_zero=False, maximum=None):
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise SettingsError(f'{label}要填数字。') from None
    if not result.is_finite() or result < 0 or (result == 0 and not allow_zero):
        raise SettingsError(f'{label}要大于 0。')
    if maximum is not None and result > maximum:
        raise SettingsError(f'{label}不能超过 {maximum}。')
    return result


def _text(value, label, limit):
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f'{label}不能为空。')
    value = value.strip()
    if len(value) > limit or any(ord(ch) < 32 for ch in value):
        raise SettingsError(f'{label}太长或含有特殊字符。')
    return value


def _base_url(value):
    value = _text(value, '接口地址', 300).rstrip('/')
    if not re.fullmatch(r'https://[A-Za-z0-9.-]+(:\d{1,5})?(/[A-Za-z0-9._~/-]*)?', value):
        raise SettingsError('接口地址要以 https:// 开头，例如 https://api.example.com/v1')
    return value


def _key(value):
    value = value.strip()
    if not value or len(value) > 500 or any(ch.isspace() or ord(ch) < 33 for ch in value) or "'" in value:
        raise SettingsError('API Key 看起来不对：不能有空格或引号。')
    return value


class ModelSettings:
    def __init__(self, root, character_id, builtins, default_name):
        self.root = Path(root)
        self.env_path = env_file(self.root)
        self.path = self.root / 'data' / character_id / 'models.json'
        self.protocol_path = self.path.with_name('model-protocol.json')
        self.journal = self.root / f'.env.models-{character_id}.pending'
        self.env_stage = self.root / f'.env.models-{character_id}.stage'
        self.builtins = dict(builtins)
        self.default = BUILTIN_PREFIX + default_name
        self.lock = threading.RLock()
        self.env_lock = _ENV_LOCK
        self.blocked = False
        self.revision = 0
        self._source_bytes = None
        with _ENV_LOCK, self.lock, exclusive_file_lock(self.path.with_name('models.json.lock')):
            self._recover()
            self.data = self._clean(self._read_protocol(self._upgrade_retired_choices(self._read())))
            self._source_bytes = self._current_bytes()

    def _current_bytes(self):
        def read(path):
            try:
                return path.read_bytes()
            except FileNotFoundError:
                return None
        current = read(self.path)
        if current is not None:
            try:
                if json.loads(current).get('model_schema') == 2:
                    return current, None
            except (ValueError, UnicodeError, AttributeError):
                pass
        return current, read(self.protocol_path)

    def reload(self):
        """Re-read models.json so an instance that lost a race can edit again after a refresh."""
        with _ENV_LOCK, self.lock, exclusive_file_lock(self.path.with_name('models.json.lock')):
            if self.blocked or self.journal.exists():
                self._recover()
            self.data = self._clean(self._read_protocol(self._upgrade_retired_choices(self._read())))
            self._source_bytes = self._current_bytes()
            self.revision += 1
        return self.public()

    def _key_available(self, provider, env=None):
        env = self._env_values() if env is None else env
        return bool((env.get(provider.get('api_key_env') or '') or '').strip())

    # ---- reading -------------------------------------------------------
    def _recover(self):
        if not self.journal.exists():
            self.blocked = False
            try:
                self.env_stage.unlink(missing_ok=True)
            except OSError:
                pass
            return
        try:
            record = json.loads(self.journal.read_text(encoding='utf-8'))
            if record['state'] == 'prepared':
                files = ((self.env_path, 'env'), (self.path, 'models'), (self.protocol_path, 'protocol'))
                for path, key in files:
                    if key not in record:  # Recovery journal written by the old two-file transaction.
                        continue
                    original = record[key]
                    if original is None:
                        path.unlink(missing_ok=True)
                        if path.parent.exists():
                            sync_directory(path.parent)
                    else:
                        mode = record.get('env_mode', 0o600) if key == 'env' else 0o600
                        atomic_write_bytes(path, base64.b64decode(original, validate=True), mode)
            elif record['state'] != 'committed':
                raise ValueError('bad transaction state')
            self.journal.unlink()
            sync_directory(self.journal.parent)
            self.env_stage.unlink(missing_ok=True)
            self.blocked = False
        except (OSError, ValueError, KeyError, TypeError):
            self.blocked = True
            raise SettingsError('模型设置上次保存未完成且无法自动恢复；已停止模型请求，请检查磁盘权限并保留配置文件。') from None

    def _upgrade_retired_choices(self, raw):
        # Old cold backups can still contain these confirmed retired built-in IDs.
        use = raw.get('use')
        if not isinstance(use, dict):
            return raw
        retired = {'claude_agent', 'claude_agent_haiku', 'claude_agent_opus', 'claude'}
        roles = [role for role, value in use.items() if role in ROLES and isinstance(value, str)
                 and value.removeprefix(BUILTIN_PREFIX) in retired
                 and value.removeprefix(BUILTIN_PREFIX) not in self.builtins]
        if not roles:
            return raw
        probe = self._clean({**raw, 'use': {}})
        roles = [role for role in roles if not self._choice_ok(probe, role, use[role])]
        if not roles:
            return raw
        candidates = [self.default, *(BUILTIN_PREFIX + name for name in self.builtins),
                      *(model['id'] for model in probe['models'])]
        available = [(model_id, self._provider(probe, model_id)) for model_id in candidates]
        available = [(model_id, provider) for model_id, provider in available if provider]
        env = self._env_values()
        fallback = next((mid for mid, provider in available if self._key_available(provider, env)),
                        available[0][0] if available else None)
        updated = dict(use)
        for role in roles:
            updated.pop(role)
            if role in ('peter', 'background') and fallback:
                updated[role] = fallback
        migrated = {**raw, 'use': updated}
        self._clean(migrated)  # An unrelated invalid choice must not be hidden by the migration.
        backup = self.path.with_name(self.path.name + '.cc-removal-backup')
        if not backup.exists():
            atomic_write_bytes(backup, self.path.read_bytes())
        atomic_write_bytes(self.path, (json.dumps(migrated, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
        return migrated

    def _read(self):
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, UnicodeError):
            raise SettingsError('模型配置 models.json 无法读取或解析；原文件已保留，请修复后重启。') from None
        if not isinstance(value, dict):
            raise SettingsError('模型配置 models.json 顶层必须是对象；原文件已保留。')
        return value

    def _read_protocol(self, value):
        # The old sidecar is an import source, never current once settings are saved.
        if value.get('model_schema') == 2:
            return value
        try:
            raw = json.loads(self.protocol_path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return value
        except (OSError, ValueError, UnicodeError):
            raise SettingsError('模型协议配置无法读取；原文件已保留。') from None
        if not isinstance(raw, dict) or any(not isinstance(item, dict) for item in raw.values()):
            raise SettingsError('模型协议配置格式错误；原文件已保留。')
        # A builtin can have only protocol options, so its old-compatible row can be absent.
        value.setdefault('builtin_overrides', {})
        if isinstance(value.get('builtin_overrides'), dict):
            for name in self.builtins:
                opts = self._protocol_overrides(raw.get('builtin:' + name, {}))
                if opts:
                    row = value['builtin_overrides'].setdefault(name, {})
                    if isinstance(row, dict):
                        row.update(opts)
        for row in value.get('models', []) if isinstance(value.get('models'), list) else ():
            if isinstance(row, dict):
                row.update(self._protocol_overrides(raw.get(self._protocol_model_key(row), {})))
        return value

    @staticmethod
    def _protocol_model_key(row):
        # Do not attach options to a different model reusing an ID in an older version.
        return json.dumps([row.get(key) for key in ('id', 'endpoint', 'model')], ensure_ascii=False)

    def _clean(self, raw):
        """Keep only entries that would pass the settings page's own checks."""
        data = {'endpoints': [], 'models': [], 'use': {}, 'limits': {},
                'request_options': {}, 'presets': {}, 'builtin_overrides': {}, 'output_limits': {},
                'authorized_models': []}
        for field, kind in (('endpoints', list), ('models', list), ('use', dict), ('limits', dict)):
            if field in raw and not isinstance(raw[field], kind):
                raise SettingsError(f'模型配置 models.json 的 {field} 格式错误；原文件已保留。')
        for item in raw.get('endpoints') or []:
            try:
                data['endpoints'].append(self._endpoint(item, existing={}))
            except (SettingsError, TypeError, AttributeError) as exc:
                raise SettingsError(f'模型配置 models.json 的接口无效：{exc}；原文件已保留。') from None
        endpoint_ids = {item['id'] for item in data['endpoints']}
        if len(endpoint_ids) != len(data['endpoints']):
            raise SettingsError('模型配置 models.json 的接口 ID 重复；原文件已保留。')
        for item in raw.get('models') or []:
            try:
                model = self._model(item, endpoint_ids)
            except (SettingsError, TypeError, AttributeError) as exc:
                raise SettingsError(f'模型配置 models.json 的模型无效：{exc}；原文件已保留。') from None
            data['models'].append(model)
        if len({item['id'] for item in data['models']}) != len(data['models']):
            raise SettingsError('模型配置 models.json 的模型 ID 重复；原文件已保留。')
        use = raw.get('use') if isinstance(raw.get('use'), dict) else {}
        for role in ROLES:
            if role in use:
                if role == 'autonomy' and use[role] == FOLLOW_CHAT:
                    continue  # follow-chat is the absence of an explicit autonomy choice
                if not self._choice_ok(data, role, use[role]):
                    raise SettingsError(f'模型配置 models.json 中 {role} 选中的模型不存在或无效；原文件已保留。')
                data['use'][role] = use[role]
        limits = raw.get('limits') if isinstance(raw.get('limits'), dict) else {}
        try:
            data['limits'] = self._limits(limits) if limits else {}
        except SettingsError as exc:
            raise SettingsError(f'模型配置 models.json 的费用上限无效：{exc}；原文件已保留。') from None
        data['presets'] = self._presets(raw.get('presets', {}))
        data['builtin_overrides'] = self._builtin_overrides(raw.get('builtin_overrides', {}), persisted=True)
        data['output_limits'] = self._output_limits(raw.get('output_limits', {}))
        data['authorized_models'] = self._authorized_models(data, raw.get('authorized_models', []))
        profiles = raw.get('route_request_options', {})
        if not isinstance(profiles, dict) or any(role not in ROLES or not isinstance(by_route, dict)
                                                for role, by_route in profiles.items()):
            raise SettingsError('模型专属请求参数格式无效。')
        data['route_request_options'] = {
            role: {key: {name: value for name, value in
                         self._request_options({role: options}).get(role, {}).items()
                         if name in ROUTE_REQUEST_FIELDS}
                   for key, options in by_route.items()}
            for role, by_route in profiles.items()
        }
        self._store_options(data, self._request_options(raw.get('request_options', {})),
                            migrate='route_request_options' not in raw)
        return data

    def _authorized_models(self, data, raw):
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise SettingsError('授权候选模型列表格式无效；原文件已保留。')
        seen, result = set(), []
        for item in raw:
            if not isinstance(item, str) or self._provider(data, item) is None:
                raise SettingsError('授权候选模型不存在或无效；原文件已保留。')
            if item not in seen:
                seen.add(item)
                result.append(item)
        return result

    @staticmethod
    def _output_limits(raw):
        if not isinstance(raw, dict) or set(raw) - {'chat', 'tools'}:
            raise SettingsError('输出上限格式无效。')
        if any(type(value) is not int or not 1 <= value <= MAX_OUTPUT_TOKENS for value in raw.values()):
            raise SettingsError('输出上限必须在 1 到 2000000 tokens 之间。')
        return dict(raw)

    def output_for(self, provider, role='peter'):
        defaults = self.effective_output_limits()
        return (output_capacity(provider, self.data, role, False)[0] or defaults['chat'],
                output_capacity(provider, self.data, role, True)[0] or defaults['tools'])

    def effective_output_limits(self):
        return {**getattr(self, 'output_defaults', {'chat': 1024, 'tools': 1024}),
                **self.data['output_limits']}

    @staticmethod
    def _protocol_overrides(raw):
        values = {key: raw[key] for key in ('requires_user_wake', 'story_thinking') if key in raw}
        if 'requires_user_wake' in values and type(values['requires_user_wake']) is not bool:
            raise SettingsError('系统唤醒边界必须是布尔值。')
        if 'story_thinking' in values and values['story_thinking'] not in ('enabled', 'disabled'):
            raise SettingsError('事件故事推理仅可开启或关闭。')
        return values

    def _builtin_overrides(self, raw, *, persisted=False):
        fields = {'model', 'base_url', 'thinking', 'max_input_tokens', 'max_output_tokens', 'input_cny_per_million',
                  'cached_input_cny_per_million', 'output_cny_per_million', 'reasoning_field', 'input_modalities',
                  'requires_user_wake', 'story_thinking'}
        if not isinstance(raw, dict) or set(raw) - set(self.builtins):
            raise SettingsError('内置模型配置无效。')
        result = {}
        for name, value in raw.items():
            if persisted and isinstance(value, dict) and 'supports_tools' in value:
                value = {key: item for key, item in value.items() if key != 'supports_tools'}
            if not isinstance(value, dict) or set(value) - fields:
                raise SettingsError('内置模型字段无效。')
            self._protocol_overrides(value)
            base = self.builtins[name]
            merged = {**base, **value}
            if not isinstance(merged['model'], str) or not merged['model'].strip() or len(merged['model']) > 200:
                raise SettingsError('内置模型名无效。')
            merged['base_url'] = _base_url(merged['base_url'])
            if merged.get('thinking', 'enabled') not in ('enabled', 'disabled'):
                raise SettingsError('思考模式无效。')
            if type(merged['max_input_tokens']) is not int or not 4096 <= merged['max_input_tokens'] <= 2_000_000:
                raise SettingsError('最长输入要在 4096 到 2000000 tokens 之间。')
            if 'max_output_tokens' in value and (type(value['max_output_tokens']) is not int
                                                  or not 1 <= value['max_output_tokens'] <= MAX_OUTPUT_TOKENS):
                raise SettingsError('内置模型输出上限必须在 1 到 2000000 tokens 之间。')
            if merged.get('reasoning_field', '') not in ('', 'reasoning_content', 'reasoning'):
                raise SettingsError('推理字段只能是 reasoning_content 或 reasoning。')
            if 'input_modalities' in merged:
                modalities = merged['input_modalities']
                if (not isinstance(modalities, list) or 'text' not in modalities
                        or any(item not in ('text', 'image') for item in modalities)
                        or len(set(modalities)) != len(modalities)):
                    raise SettingsError('输入能力只能是 text 或 image，且必须包含 text。')
            for field in ('input_cny_per_million', 'cached_input_cny_per_million', 'output_cny_per_million'):
                merged[field] = _decimal(merged[field], field, allow_zero=True, maximum=Decimal(10000))
            if merged['cached_input_cny_per_million'] > merged['input_cny_per_million']:
                raise SettingsError('缓存输入价格不能比输入价格高。')
            result[name] = {key: str(merged[key]) if key.endswith('_cny_per_million') else merged[key]
                            for key in value}
        return result

    def _effective_id(self, data, role):
        selected = self._selected(data, role)
        if selected == FOLLOW_CHAT or (role == 'delegate' and selected is None):
            return self._selected(data, 'peter')
        return selected

    def _active_provider(self, data, role):
        return self._provider(data, self._effective_id(data, role)) or {}

    def _store_options(self, data, options, *, migrate=False, previous=None):
        profiles = data['route_request_options']
        generic = data['request_options'] = {}
        for role in ROLES:
            current = options.get(role, {})
            basic = {key: value for key, value in current.items() if key not in ROUTE_REQUEST_FIELDS}
            if basic:
                generic[role] = basic
            if not migrate and previous is None:
                continue
            provider = self._active_provider(data, role)
            route = _route_key(provider)
            before = self._active_provider(previous, role) if previous is not None else {}
            # An options echo from a model/endpoint edit cannot rebind provider fields.
            scoped = {key: value for key, value in current.items() if key in ROUTE_REQUEST_FIELDS}
            if route is None or (previous is not None and _route_key(before) != route):
                old = request_options_for(before, previous, role) if previous is not None else {}
                if scoped and any(old.get(key) != value for key, value in scoped.items()):
                    raise SettingsError('请先保存模型选择，再设置该模型的专属请求参数。')
                continue
            if scoped or route in profiles.get(role, {}):
                by_route = profiles.setdefault(role, {})
                if scoped:
                    by_route[route] = scoped
                else:
                    by_route.pop(route, None)
                if not by_route:
                    profiles.pop(role, None)

    def _public_options(self, data):
        return {role: options for role in ROLES
                if (options := request_options_for(self._active_provider(data, role), data, role))}

    @staticmethod
    def _request_options(raw):
        if not isinstance(raw, dict) or any(role not in ROLES for role in raw):
            raise SettingsError('高级参数用途无效。')
        result = {}
        for role, value in raw.items():
            if not isinstance(value, dict) or set(value) - REQUEST_FIELDS:
                raise SettingsError('高级参数包含不支持的字段。')
            options = {}
            for key in ('temperature', 'top_p'):
                if key in value:
                    number = value[key]
                    if type(number) not in (int, float) or not math.isfinite(number) or not 0 <= number <= (2 if key == 'temperature' else 1):
                        raise SettingsError(f'{key} 超出范围。')
                    options[key] = number
            if 'max_tokens' in value:
                number = value['max_tokens']
                if type(number) is not int or not 1 <= number <= MAX_OUTPUT_TOKENS:
                    raise SettingsError('输出长度必须在 1 到 2000000 tokens 之间。')
                options['max_tokens'] = number
            if 'reasoning_effort' in value:
                if value['reasoning_effort'] not in ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'):
                    raise SettingsError('推理强度只能是 none、minimal、low、medium、high、xhigh 或 max。')
                options['reasoning_effort'] = value['reasoning_effort']
            body = value.get('extra_body', {})
            if not isinstance(body, dict):
                raise SettingsError('自定义请求体必须是有效 JSON。')
            _validate_extra(body)
            try:
                body_size = len(json.dumps(body, ensure_ascii=False, allow_nan=False))
            except (TypeError, ValueError):
                raise SettingsError('自定义请求体必须是有效 JSON。') from None
            if body_size > 4096:
                raise SettingsError('自定义请求体过长。')
            if body:
                options['extra_body'] = body
            headers = value.get('extra_headers', {})
            if not isinstance(headers, dict) or len(headers) > 12:
                raise SettingsError('自定义请求头格式无效或数量过多。')
            for name, content in headers.items():
                if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,60}', name)
                        or re.search(r'authorization|cookie|key|token|secret|password|host|content-length', name, re.I)
                        or not isinstance(content, str) or not content or len(content) > 256
                        or not content.isprintable() or re.search(r'(?i)(sk-|gh[pousr]_|bearer\s)', content)):
                    raise SettingsError('自定义请求头不能包含凭据或受保护字段。')
            if headers:
                options['extra_headers'] = headers
            if options:
                result[role] = options
        return result

    @classmethod
    def _presets(cls, raw):
        if not isinstance(raw, dict) or len(raw) > 12:
            raise SettingsError('预设格式无效或数量过多。')
        result = {}
        for name, options in raw.items():
            if not isinstance(name, str) or not re.fullmatch(r'[\w\u4e00-\u9fff -]{1,40}', name):
                raise SettingsError('预设名称无效。')
            # Presets are purpose-independent; validate through the same request path.
            result[name] = cls._request_options({'peter': options}).get('peter', {})
        return result

    def _endpoint(self, item, existing):
        endpoint_id = item.get('id')
        if not (isinstance(endpoint_id, str) and ID_PATTERN.fullmatch(endpoint_id) and endpoint_id[0] == 'e'):
            endpoint_id = 'e' + secrets.token_hex(3)
            while endpoint_id in existing:
                endpoint_id = 'e' + secrets.token_hex(3)
        return {'id': endpoint_id, 'name': _text(item.get('name'), '接口名字', 40),
                'base_url': _base_url(item.get('base_url')),
                'key_env': f'VEIL_KEY_{endpoint_id.upper()}'}

    def _model(self, item, endpoint_ids):
        model_id = item.get('id')
        if not (isinstance(model_id, str) and ID_PATTERN.fullmatch(model_id) and model_id[0] == 'm'):
            model_id = 'm' + secrets.token_hex(3)
        endpoint = item.get('endpoint')
        if endpoint not in endpoint_ids:
            raise SettingsError('模型要选一个接口。')
        billing = item.get('billing')
        if billing not in ('call', 'tokens'):
            raise SettingsError('计费方式要选“按次”或“按 token”。')
        model = {'id': model_id, 'endpoint': endpoint, 'model': _text(item.get('model'), '模型名', 200),
                 'label': (_text(item['label'], '显示名', 40) if str(item.get('label') or '').strip() else ''),
                 'thinking': item.get('thinking', True) is not False, 'billing': billing}
        if billing == 'call':
            model['cny_per_call'] = str(_decimal(item.get('cny_per_call'), '每次价格', maximum=Decimal(100)))
        else:
            model['input_cny_per_million'] = str(_decimal(item.get('input_cny_per_million'), '输入价格',
                                                          maximum=Decimal(10000)))
            model['output_cny_per_million'] = str(_decimal(item.get('output_cny_per_million'), '输出价格',
                                                           maximum=Decimal(10000)))
            cached = item.get('cached_input_cny_per_million')
            cached = (Decimal(model['input_cny_per_million']) if cached in (None, '')
                      else _decimal(cached, '缓存输入价格', allow_zero=True))
            if cached > Decimal(model['input_cny_per_million']):
                raise SettingsError('缓存输入价格不能比输入价格高。')
            model['cached_input_cny_per_million'] = str(cached)
        max_input = item.get('max_input_tokens', DEFAULT_MAX_INPUT)
        try:
            max_input = int(max_input)
        except (TypeError, ValueError):
            raise SettingsError('最长输入要填整数。') from None
        if not 4096 <= max_input <= 2_000_000:
            raise SettingsError('最长输入要在 4096 到 2000000 tokens 之间。')
        model['max_input_tokens'] = max_input
        advertised_output = item.get('provider_output_tokens')
        if type(advertised_output) is int and 0 < advertised_output <= 2_000_000:
            model['provider_output_tokens'] = advertised_output
        reasoning_field = str(item.get('reasoning_field') or '').strip()
        if reasoning_field and reasoning_field not in ('reasoning_content', 'reasoning'):
            raise SettingsError('推理字段只能是 reasoning_content 或 reasoning。')
        if reasoning_field:
            model['reasoning_field'] = reasoning_field
        modalities = item.get('input_modalities')
        if modalities is not None:
            if (not isinstance(modalities, list) or not modalities or 'text' not in modalities
                    or any(value not in ('text', 'image') for value in modalities)):
                raise SettingsError('输入能力只能是 text 或 image，且必须包含 text。')
            model['input_modalities'] = modalities
        model.update(self._protocol_overrides(item))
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
            provider = self.builtins.get(name)
            if provider is None:
                return None
            merged = {**provider, **data.get('builtin_overrides', {}).get(name, {})}
            for key in ('input_cny_per_million', 'cached_input_cny_per_million', 'output_cny_per_million'):
                merged[key] = Decimal(merged[key])
            return merged
        model = next((item for item in data['models'] if item['id'] == model_id), None)
        endpoint = model and next((item for item in data['endpoints'] if item['id'] == model['endpoint']), None)
        if not endpoint:
            return None
        provider = {'model': model['model'], 'base_url': endpoint['base_url'],
                    'api_key_env': endpoint['key_env'],
                    'thinking': 'enabled' if model['thinking'] else 'disabled',
                    'max_input_tokens': model['max_input_tokens'],
                    'label': model['label'] or model['model'], 'endpoint_name': endpoint['name']}
        provider.update(self._protocol_overrides(model))
        if model.get('provider_output_tokens'):
            provider['provider_output_tokens'] = model['provider_output_tokens']
        if model.get('reasoning_field'):
            provider['reasoning_field'] = model['reasoning_field']
        if model.get('input_modalities'):
            provider['input_modalities'] = model['input_modalities']
        if model['billing'] == 'call':
            provider['cny_per_call'] = Decimal(model['cny_per_call'])
            for key in ('input_cny_per_million', 'cached_input_cny_per_million', 'output_cny_per_million'):
                provider[key] = Decimal(0)
        else:
            for key in ('input_cny_per_million', 'cached_input_cny_per_million', 'output_cny_per_million'):
                provider[key] = Decimal(model[key])
        return provider

    def _choice_ok(self, data, role, model_id):
        if role in ('glance', 'autonomy') and model_id == FOLLOW_CHAT:
            return True
        provider = self._provider(data, model_id)
        return provider is not None

    def selected(self, role):
        """Stored selection; an empty delegate role follows chat."""
        with self.lock:
            return self._selected(self.data, role)

    def _selected(self, data, role):
        if role == 'delegate':
            return data['use'].get('delegate')
        if role == 'glance':
            stored = data['use'].get('glance')
            if stored is not None:
                return stored
            # Preserve the recipient of screen captures for existing, unset roles.
            for item in data['models']:
                names = ((item.get('label') or '').lower(), item['model'].lower())
                if any(GLANCE_DEFAULT_MODEL in name for name in names) and self._provider(data, item['id']):
                    return item['id']
            for name, provider in self.builtins.items():
                if GLANCE_DEFAULT_MODEL in name.lower() or GLANCE_DEFAULT_MODEL in provider['model'].lower():
                    return BUILTIN_PREFIX + name
            return FOLLOW_CHAT
        if role == 'autonomy' and 'autonomy' not in data['use']:
            chat_id = data['use'].get('peter', self.default)
            if self._choice_ok(data, role, chat_id):
                return chat_id
            if self._choice_ok(data, role, self.default):
                return self.default
            for name in self.builtins:
                candidate = BUILTIN_PREFIX + name
                if self._choice_ok(data, role, candidate):
                    return candidate
            for item in data['models']:
                if self._choice_ok(data, role, item['id']):
                    return item['id']
            return None
        return data['use'].get(role, self.default)

    # ---- what the program uses ----------------------------------------
    def chosen(self, role):
        """(model id, provider name for SYSTEM FACTS, provider dict) for a configured role."""
        with self.lock:
            if self.blocked:
                raise SettingsError('模型设置保存未完成；已停止模型请求，请重启恢复。')
            model_id = self._effective_id(self.data, role)
            if role == 'autonomy' and model_id is None:
                raise SettingsError('自主活动尚无可用的 API 模型；请先添加或启用一个 API 模型。')
            provider = self._provider(self.data, model_id)
            if provider is None:
                if role == 'peter':
                    raise SettingsError('还没有可用的聊天模型；请先在模型设置里选择。')
                if role == 'background':
                    raise SettingsError('还没有可用的记忆后台模型；请先在模型设置里选择。')
                raise SettingsError(f'{role} 选中的模型无效；已停止模型请求。')
            if model_id.startswith(BUILTIN_PREFIX):
                name = model_id[len(BUILTIN_PREFIX):]
            else:
                name = provider['endpoint_name']
            return model_id, name, provider

    def startup_choice(self, role):
        """Like chosen(), but None instead of an exception when Lan has no usable model yet.

        Peter must still be able to start and open the settings page after the old CC model is gone.
        A blocked settings transaction still raises; an empty selection is not an error at startup.
        """
        with self.lock:
            if self.blocked:
                raise SettingsError('模型设置保存未完成；已停止模型请求，请重启恢复。')
            if self._provider(self.data, self.selected(role)) is None:
                return None
            return self.chosen(role)

    def primary_id(self, role='peter'):
        with self.lock:
            model_id = self._effective_id(self.data, role)
            return model_id if self._provider(self.data, model_id) is not None else None

    def is_authorized(self, model_id, *, role='peter'):
        with self.lock:
            if self.blocked or not isinstance(model_id, str):
                return False
            if self._provider(self.data, model_id) is None:
                return False
            return model_id == self.primary_id(role) or model_id in self.data.get('authorized_models', ())

    def authorized_candidates(self, role='peter'):
        """Ordered authorized candidates for role: configured primary first, then explicit authorized_models."""
        with _ENV_LOCK, self.lock:
            if self.blocked:
                raise SettingsError('模型设置保存未完成；已停止模型请求，请重启恢复。')
            env = self._env_values()
            primary = self.primary_id(role)
            ordered = ([primary] if primary else []) + list(self.data.get('authorized_models', ()))
            seen, items = set(), []
            for model_id in ordered:
                if not model_id or model_id in seen:
                    continue
                provider = self._provider(self.data, model_id)
                if provider is None:
                    continue
                seen.add(model_id)
                provider['_settings_revision'] = self.revision
                provider['_request_options'] = request_options_for(provider, self.data, role)
                name = (model_id[len(BUILTIN_PREFIX):] if model_id.startswith(BUILTIN_PREFIX)
                        else provider.get('endpoint_name', ''))
                items.append({
                    'id': model_id, 'name': name, 'provider': provider,
                    'is_default': model_id == primary, 'authorized': True,
                    'key_set': self._key_available(provider, env),
                })
            return items

    def _public_use(self, role):
        if role == 'autonomy':
            return self.selected(role) if 'autonomy' in self.data['use'] else FOLLOW_CHAT
        if role in ('glance', 'delegate'):
            return self.selected(role)
        choice = self.startup_choice(role)
        return None if choice is None else choice[0]

    def limits(self):
        # self.data is replaced atomically on every load/save/use, never mutated in place.
        limits = self.data['limits']
        if not limits:
            return DEFAULT_DAILY, DEFAULT_MONTHLY
        return Decimal(limits['daily_cny']), Decimal(limits['monthly_cny'])

    def _env_values(self):
        try:
            from dotenv import dotenv_values
            return dotenv_values(self.env_path, interpolate=False, encoding='utf-8-sig')
        except (OSError, UnicodeError):
            return {}

    def public(self):
        """What the settings page shows. Keys are never sent; only whether one is saved and its last 4."""
        with self.lock:
            env = self._env_values()
            endpoints = []
            for item in self.data['endpoints']:
                key = (env.get(item['key_env']) or '').strip()
                endpoints.append({'id': item['id'], 'name': item['name'], 'base_url': item['base_url'],
                                  'key_set': bool(key), 'key_hint': ('…' + key[-4:]) if len(key) >= 8 else ''})
            models = []
            for name, provider in self.builtins.items():
                effective = self._provider(self.data, BUILTIN_PREFIX + name)
                models.append({'id': BUILTIN_PREFIX + name, 'builtin': True,
                               'label': f'{provider.get("label", name)}（内置）', 'kind': provider.get('kind'),
                               'model': effective['model'], 'base_url': effective['base_url'],
                               'api_key_env': provider['api_key_env'], 'thinking': effective.get('thinking', 'enabled'),
                               'max_input_tokens': effective['max_input_tokens'],
                               'max_output_tokens': effective.get('max_output_tokens'),
                               'reasoning_field': effective.get('reasoning_field', ''),
                               **self._protocol_overrides(effective),
                               'input_modalities': effective.get('input_modalities'),
                               'input_cny_per_million': str(effective['input_cny_per_million']),
                               'cached_input_cny_per_million': str(effective['cached_input_cny_per_million']),
                               'output_cny_per_million': str(effective['output_cny_per_million']),
                               'overridden': name in self.data['builtin_overrides'], 'endpoint_name': name,
                               'key_set': bool((env.get(provider['api_key_env']) or '').strip())})
            names = {item['id']: item['name'] for item in endpoints}
            keys = {item['id']: item['key_set'] for item in endpoints}
            for item in self.data['models']:
                models.append({**item, 'builtin': False, 'endpoint_name': names.get(item['endpoint'], ''),
                               'key_set': keys.get(item['endpoint'], False)})
            daily, monthly = self.limits()
            use = {role: self._public_use(role) for role in ROLES}
            notice = ''
            choice = self.startup_choice('peter')
            if choice is None:
                notice = '还没有可用的聊天模型；请在模型设置里添加接口和模型。'
            elif not self._key_available(choice[2]):
                notice = '当前聊天模型缺少 API Key；请填写 Key 或在模型设置里重新选择。'
            return {'endpoints': endpoints, 'models': models, 'use': use,
                    'use_explicit': {role: role in self.data['use'] for role in ROLES},
                    'migration_notice': notice,
                    'request_options': self._public_options(self.data), 'presets': self.data['presets'],
                    'builtin_overrides': self.data['builtin_overrides'],
                    'output_limits': self.effective_output_limits(), 'output_ceiling': MAX_OUTPUT_TOKENS,
                    'output_limit_overrides': dict(self.data['output_limits']),
                    'authorized_models': list(self.data['authorized_models']),
                    'limits': {'daily_cny': format_cny(daily), 'monthly_cny': format_cny(monthly)}}

    # ---- changes from the settings page -------------------------------
    def fallback_change(self, payload):
        """Build a one-model change from the latest list under the caller’s save lock."""
        item = payload['fallback']
        if (set(payload) != {'fallback'} or not isinstance(item, dict)
                or set(item) != {'id', 'enabled'} or not isinstance(item['id'], str)
                or type(item['enabled']) is not bool):
            raise SettingsError('备用模型设置无效。')
        model_id = item['id']
        selected = list(self.data['authorized_models'])
        if item['enabled'] and model_id not in selected:
            selected.append(model_id)
        elif not item['enabled'] and model_id in selected:
            selected.remove(model_id)
        return {'authorized_models': selected}

    def runtime_save_changes(self, payload):
        """Compare request-sensitive model edits before saving a busy session."""
        requested_output_limits = self._output_limits(payload.get('output_limits', self.data['output_limits']))
        output_change = (
            'output_limits' in payload
            and requested_output_limits != self.data['output_limits']
            and requested_output_limits != self.effective_output_limits()
        )
        builtin_change = self._builtin_overrides(
            payload.get('builtin_overrides', self.data['builtin_overrides'])
        ) != self.data['builtin_overrides']
        return output_change, builtin_change

    def save(self, payload):
        """Save configuration using the existing model-settings transaction."""
        if not isinstance(payload, dict):
            raise SettingsError('设置格式不对。')
        endpoints_in = payload.get('endpoints') or []
        models_in = payload.get('models') or []
        if (not isinstance(endpoints_in, list) or not isinstance(models_in, list)
                or len(endpoints_in) > MAX_ENDPOINTS or len(models_in) > MAX_MODELS):
            raise SettingsError('接口或模型太多了。')
        with _ENV_LOCK, self.lock, exclusive_file_lock(self.path.with_name('models.json.lock')):
            if self.blocked or self.journal.exists():
                self._recover()
                self._source_bytes = self._current_bytes()
            if self._current_bytes() != self._source_bytes:
                raise SettingsError('模型配置已被另一个进程修改；请刷新模型设置后重试。')
            if 'endpoints' not in payload and 'models' not in payload:
                # A limits-only save (the budget workspace) must not wipe endpoints, models,
                # keys or the role selections by treating the missing lists as empty.
                endpoints = [dict(item) for item in self.data['endpoints']]
                models = [dict(item) for item in self.data['models']]
                endpoint_ids = {item['id'] for item in endpoints}
                new_keys = {}
            else:
                endpoints, new_keys = [], {}
                known = {item['id']: item for item in self.data['endpoints']}
                taken = set(known)
                for item in endpoints_in:
                    if not isinstance(item, dict):
                        raise SettingsError('设置格式不对。')
                    endpoint = self._endpoint(item, existing=taken)
                    taken.add(endpoint['id'])
                    key = item.get('key')
                    if isinstance(key, str) and key.strip():
                        new_keys[endpoint['key_env']] = _key(key)
                    elif endpoint['id'] not in known:
                        raise SettingsError(f'新接口“{endpoint["name"]}”要填 API Key。')
                    elif endpoint['base_url'] != known[endpoint['id']]['base_url']:
                        raise SettingsError('接口地址已变更，请填写该地址的 API Key 后再保存。')
                    endpoints.append(endpoint)
                if len({item['name'] for item in endpoints}) != len(endpoints):
                    raise SettingsError('两个接口不能同名。')
                if len({item['id'] for item in endpoints}) != len(endpoints):
                    raise SettingsError('两个接口不能使用相同 ID。')
                endpoint_ids = {item['id'] for item in endpoints}
                models = []
                changed_urls = {endpoint['id'] for endpoint in endpoints if endpoint['id'] in known
                                and known[endpoint['id']]['base_url'] != endpoint['base_url']}
                previous_models = {item['id']: item for item in self.data['models']}
                for item in models_in:
                    if not isinstance(item, dict):
                        raise SettingsError('设置格式不对。')
                    previous = previous_models.get(item.get('id'), {}) if isinstance(item.get('id'), str) else {}
                    if ('input_modalities' not in item and 'input_modalities' in previous
                            and all(item.get(key) == previous.get(key) for key in ('endpoint', 'model'))):
                        item = {**item, 'input_modalities': previous['input_modalities']}
                    model = self._model(item, endpoint_ids)
                    if model['endpoint'] in changed_urls:
                        model.pop('provider_output_tokens', None)
                    models.append(model)
                if len({item['id'] for item in models}) != len(models):
                    raise SettingsError('两个模型不能使用相同 ID。')
            limits = (self._limits(payload.get('limits') or {}) if 'limits' in payload
                      else dict(self.data['limits']))
            request_options = payload.get('request_options', self._public_options(self.data))
            if 'request_parameters' in payload:
                role, values = basic_request_update(payload)
                current = {key: value for key, value in request_options.get(role, {}).items()
                           if key not in BASIC_REQUEST_FIELDS}
                request_options = {**request_options, role: {**current, **values}}
            request_options = self._request_options(request_options)
            presets = self._presets(payload.get('presets', self.data['presets']))
            builtin_overrides = self._builtin_overrides(payload.get('builtin_overrides', self.data['builtin_overrides']))
            output_limits = self._output_limits(payload.get('output_limits', self.data['output_limits']))
            builtin_keys = payload.get('builtin_keys', {})
            if not isinstance(builtin_keys, dict) or set(builtin_keys) - set(self.builtins):
                raise SettingsError('内置模型密钥设置无效。')
            for name, key in builtin_keys.items():
                if not isinstance(key, str):
                    raise SettingsError('API Key 格式无效。')
                new_keys[self.builtins[name]['api_key_env']] = _key(key)
            data = {'endpoints': endpoints, 'models': models, 'use': {}, 'limits': limits,
                    'request_options': self.data['request_options'], 'presets': presets,
                    'route_request_options': {role: dict(profiles) for role, profiles
                                              in self.data['route_request_options'].items()},
                    'builtin_overrides': builtin_overrides, 'output_limits': output_limits,
                    'authorized_models': []}
            if 'authorized_models' in payload:
                data['authorized_models'] = self._authorized_models(data, payload.get('authorized_models'))
            else:
                data['authorized_models'] = [mid for mid in self.data['authorized_models']
                                             if self._provider(data, mid) is not None]
            use = payload.get('use') if isinstance(payload.get('use'), dict) else self.data['use']
            for role in ROLES:
                model_id = use.get(role, self.data['use'].get(role))
                if role == 'autonomy' and model_id == FOLLOW_CHAT:
                    continue
                if self._choice_ok(data, role, model_id):
                    data['use'][role] = model_id
            if 'request_options' in payload or 'request_parameters' in payload:
                self._store_options(data, request_options, previous=self.data)
            removed = [item['key_env'] for item in self.data['endpoints'] if item['id'] not in endpoint_ids]
            if not new_keys and not removed:
                self._write(data)
                self.data = data
                self._source_bytes = self._current_bytes()
                self.revision += 1
                return self.public()
            record = {'state': 'prepared', 'env': snapshot_base64(self.env_path),
                      'models': snapshot_base64(self.path),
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
            self.data = data
            self._source_bytes = self._current_bytes()
            self.revision += 1
            try:
                self.journal.unlink()
                sync_directory(self.journal.parent)
            except OSError:
                # The files and the committed marker are durable. A leftover marker is
                # cleaned on restart; cleanup must not turn a committed save into failure.
                pass
            return self.public()

    def use(self, role, model_id):
        if role not in ROLES:
            raise SettingsError('不认识的用途。')
        with _ENV_LOCK, self.lock, exclusive_file_lock(self.path.with_name('models.json.lock')):
            if self.blocked or self.journal.exists():
                raise SettingsError('模型设置保存未完成；请重启恢复后再切换。')
            if self._current_bytes() != self._source_bytes:
                raise SettingsError('模型配置已被另一个进程修改；请刷新模型设置后重试。')
            if role == 'delegate' and model_id in (None, ''):
                data = {**self.data, 'use': {key: value for key, value in self.data['use'].items()
                                             if key != 'delegate'}}
                self._write(data)
                self.data = data
                self._source_bytes = self._current_bytes()
                self.revision += 1
                return None, None, None
            if role == 'autonomy' and model_id == FOLLOW_CHAT:
                data = {**self.data, 'use': {key: value for key, value in self.data['use'].items()
                                             if key != 'autonomy'}}
                self._write(data)
                self.data = data
                self._source_bytes = self._current_bytes()
                self.revision += 1
                return None, None, None
            if not self._choice_ok(self.data, role, model_id):
                raise SettingsError('这个模型已经不在列表里了。')
            data = {**self.data, 'use': {**self.data['use'], role: model_id}}
            self._write(data)
            self.data = data
            self._source_bytes = self._current_bytes()
            self.revision += 1
            return self.chosen(role)

    def _write(self, data):
        raw = json.dumps({**data, 'model_schema': 2}, ensure_ascii=False, indent=2)
        atomic_write_bytes(self.path, (raw + '\n').encode('utf-8'))

    def _write_env(self, new_keys, removed):
        if not new_keys and not removed:
            return
        from dotenv import set_key, unset_key
        staged = self.env_stage
        try:
            if self.env_path.exists():
                shutil.copy2(self.env_path, staged)
            else:
                staged.write_text('', encoding='utf-8')
            os.chmod(staged, stat.S_IMODE(self.env_path.stat().st_mode) if self.env_path.exists() else 0o600)
            for name, value in new_keys.items():
                set_key(staged, name, value, quote_mode='always', encoding='utf-8')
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
        """Fetch available model IDs from an OpenAI-compatible relay /models endpoint."""
        import httpx

        endpoint = None
        if isinstance(endpoint_id, str) and endpoint_id.strip():
            target_id = endpoint_id.strip()
            with self.lock:
                endpoint = next((dict(item) for item in self.data['endpoints'] if item['id'] == target_id), None)
            if endpoint is None:
                raise SettingsError('选中的接口不存在，请刷新模型设置后重试。')
        resolved_url = _base_url(base_url) if isinstance(base_url, str) and base_url.strip() else (
            endpoint['base_url'] if endpoint is not None else ''
        )
        if not resolved_url:
            raise SettingsError('请先填写接口地址。')
        if isinstance(key, str) and key.strip():
            resolved_key = _key(key)
        elif endpoint is not None:
            # An unsaved URL must never inherit a saved credential for another address.
            if resolved_url.removesuffix('/models') != endpoint['base_url'].removesuffix('/models'):
                raise SettingsError('接口地址已变更，请填写该地址的 API Key 后再拉取。')
            with self.env_lock:
                resolved_key = (self._env_values().get(endpoint['key_env']) or '').strip()
        else:
            resolved_key = ''
        if not resolved_key:
            raise SettingsError('这个接口还没有填写 API Key，请先填写后再拉取。')

        models_url = (resolved_url[:-7] if resolved_url.endswith('/models') else resolved_url) + '/models'
        try:
            response = httpx.get(
                models_url,
                headers={'Authorization': f'Bearer {resolved_key}', 'Accept': 'application/json'},
                timeout=timeout,
                follow_redirects=False,
            )
        except httpx.TimeoutException:
            raise SettingsError('拉取模型列表超时，请检查网络或中转站地址。') from None
        except httpx.HTTPError:
            raise SettingsError('连不上这个中转站接口，请检查网络和地址。') from None

        if 300 <= response.status_code < 400:
            raise SettingsError('接口返回了重定向，请检查接口地址是否完整（例如是否含 /v1）。')
        if response.status_code in (401, 403):
            raise SettingsError(f'接口鉴权失败（HTTP {response.status_code}），请检查 API Key。')
        if response.status_code in (404, 405):
            raise SettingsError(f'这个中转站不支持 /models 列表接口（HTTP {response.status_code}），请手动填写模型名。')
        if response.status_code >= 400:
            raise SettingsError(f'拉取模型列表失败（HTTP {response.status_code}）。')

        try:
            payload = response.json()
        except ValueError:
            raise SettingsError('接口返回的模型列表不是有效 JSON，请手动填写模型名。') from None

        raw_items = (
            payload.get('data') if isinstance(payload, dict) and isinstance(payload.get('data'), list)
            else payload.get('models') if isinstance(payload, dict) and isinstance(payload.get('models'), list)
            else payload if isinstance(payload, list)
            else None
        )
        if raw_items is None:
            raise SettingsError('接口返回的模型列表格式无法识别，请手动填写模型名。')

        seen = set()
        models = []
        for entry in raw_items:
            if isinstance(entry, str):
                model_id, owner = entry.strip(), ''
            elif isinstance(entry, dict):
                raw_id = entry.get('id') or entry.get('name') or ''
                model_id = raw_id.strip() if isinstance(raw_id, str) else ''
                raw_owner = entry.get('owned_by') or ''
                owner = raw_owner.strip() if isinstance(raw_owner, str) else ''
            else:
                continue
            if not model_id or len(model_id) > 200 or any(ord(ch) < 32 for ch in model_id):
                continue
            if model_id in seen:
                continue
            seen.add(model_id)
            item = {'id': model_id}
            if owner and len(owner) <= 60:
                item['owned_by'] = owner
            if isinstance(entry, dict):
                limit, output = entry.get('max_input_tokens'), entry.get('max_output_tokens')
                if type(output) is int and 0 < output <= 2_000_000:
                    item['max_output_tokens'] = output
                if limit is None:
                    window = entry.get('context_window')
                    if type(window) is int and type(output) is int and 0 < output < window:
                        limit = window - output
                if type(limit) is int and 4096 <= limit <= 2_000_000:
                    item['max_input_tokens'] = limit
            models.append(item)
            if len(models) >= 500:
                break
        if not models:
            raise SettingsError('接口没有返回可用模型，请手动填写模型名。')
        models.sort(key=lambda item: item['id'].casefold())
        return models

