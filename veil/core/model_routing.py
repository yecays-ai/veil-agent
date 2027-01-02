"""Authorized model selection, failover, cooldowns and output fitting."""
import json
import logging
import re
import sys
import threading
import time
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from inspect import getattr_static
from ipaddress import ip_address
from urllib.parse import urlsplit

from veil.core.agent_types import (
    CHAT_MODEL_SLOT,
    BudgetExceeded,
    ModelStopped,
    RequestFailed,
    RequestNotSent,
    TooLong,
    UserError,
    format_cny,
    now,
)
from veil.core.budget import token_calibration_key
from veil.core.facts import (
    is_deepseek_official,
    minimum_output_tokens,
    requires_user_wake_after_system,
    uses_official_responses,
)
from veil.core.model_client import (
    ModelConnectionFailed,
    SubscriptionLimit,
    complete_reserved_request,
    invalid_payload,
)
from veil.core.model_request import (
    _portable_history,
    fit_attempt_output,
    is_image_input_rejection,
    messages_have_images,
    planning_output,
    prepare_request,
    remaining_wake_budget,
)
from veil.core.model_settings import (
    BUILTIN_PREFIX,
    PLAN_LOGIN,
    PLAN_PROTOCOL,
    TOKEN_PRICES,
    SettingsError,
    billing_route_key,
    is_subscription_route,
)
from veil.paths import atomic_write_bytes
from veil.system import ledger_recovery

_LOG = logging.getLogger(__name__)
TRANSIENT_COOLDOWN_BASE_SECONDS, RATE_LIMIT_COOLDOWN_BASE_SECONDS = 60, 30
AUTH_COOLDOWN_SECONDS, MAX_COOLDOWN_SECONDS, MAX_RECENT_FAILURES, MAX_RECENT_LATENCIES = 900, 1800, 5, 10
COOLDOWN_KINDS = ('rate_limit', 'timeout', 'unavailable', 'auth')
TERMINAL_FAILURE_KINDS = ('provider_error', 'image_unsupported', 'invalid_payload', 'subscription_limit')
CONTEXT_LIMIT_MARKERS = (
    'context_length_exceeded', 'maximum context length', 'context window exceeded', 'prompt is too long',
    'input token count exceeds', 'input tokens exceed', '上下文长度超过', '超过最大上下文', '输入 token 超过',
)

MODEL_ROUTING_TOOL = {'type': 'function', 'function': {
    'name': 'swap_brain',
    'description': 'Inspect models, routes, capabilities, failures, cooldowns, latency and cost. Switch only for this turn.',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['inspect', 'select', 'reset']},
        'model_id': {'type': 'string', 'maxLength': 80, 'description': 'Select an authorized ID from inspect.'},
        'reason': {'type': 'string'},
    }, 'required': ['action'], 'additionalProperties': False},
}}


def read_routing_state(path):
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'version': 1, 'candidates': {}}
    except (OSError, ValueError) as exc:
        raise UserError('模型切换记录无法读取；暂停派发，原记录未覆盖。') from exc
    if not isinstance(state, dict):
        raise UserError('模型切换记录格式无效；暂停派发，原记录未覆盖。')
    if not isinstance(state.get('candidates'), dict):
        state['candidates'] = {}
    return state


def save_routing_state(path, state):
    atomic_write_bytes(path, (json.dumps(state, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))


def _now_dt(clock=None):
    if callable(clock):
        val = clock()
        dt = val if isinstance(val, datetime) else datetime.fromisoformat(str(val))
        return dt if dt.tzinfo is not None else dt.astimezone()
    return datetime.now().astimezone()


def _parse_iso(value):
    try:
        dt = datetime.fromisoformat(value) if isinstance(value, str) and value else None
        return dt if dt is None or dt.tzinfo is not None else dt.astimezone()
    except ValueError:
        return None


def _redact(text):
    return re.sub(r'(sk-|Bearer\s+)[A-Za-z0-9._-]+', r'\1***', str(text or ''))[:400]


def _retry_after_seconds(exc):
    headers = getattr(getattr(exc, 'response', None), 'headers', None)
    raw = (headers.get('retry-after') or headers.get('Retry-After')) if hasattr(headers, 'get') else None
    raw = getattr(exc, 'retry_after', None) if raw is None else raw
    try:
        return val if raw is not None and (val := float(str(raw).strip())) >= 0 else None
    except ValueError:
        return None


def _internet_connected():
    if sys.platform != 'win32':
        return True
    import pythoncom
    from win32com.client import Dispatch

    pythoncom.CoInitialize()
    try:
        return Dispatch('{DCB00C01-570F-4A9B-8D69-199FDBA5723B}').IsConnectedToInternet
    except pythoncom.com_error:
        return True  # Unknown connectivity leaves provider cooldowns in charge.
    finally:
        pythoncom.CoUninitialize()


def _local_endpoint(provider):
    host = urlsplit(provider.get('base_url', '')).hostname or ''
    try:
        return ip_address(host).is_private
    except ValueError:
        return host == 'localhost' or host.endswith('.local')


def _can_auto_resume(failures):
    reasons = (item.get('reason') for item in failures or () if isinstance(item, dict))
    return not failures or any(r in ('rate_limit', 'timeout', 'unavailable', 'offline')
                               or str(r).startswith('in_cooldown:') for r in reasons)


def classify_provider_error(exc):
    if isinstance(exc, SubscriptionLimit):
        return 'subscription_limit', False, None
    status, name, retry_after = getattr(exc, 'status_code', None), type(exc).__name__, _retry_after_seconds(exc)
    lowered = (str(getattr(exc, 'code', '') or '') + ' ' + str(getattr(exc, 'message', None) or exc)).casefold()
    if invalid_payload(exc):
        return 'invalid_payload', False, None
    if any(m in lowered for m in CONTEXT_LIMIT_MARKERS):
        return 'context_limit', True, None
    if status in (400, 429) and 'schema type field' in lowered and 'functiondeclaration' in lowered:
        return 'tool_schema_rejected', True, None
    if status in (401, 403) or name in ('AuthenticationError', 'PermissionDeniedError'):
        return 'auth', True, None
    if status == 429 or name == 'RateLimitError':
        return 'rate_limit', True, retry_after
    if status in (408, 504) or isinstance(exc, TimeoutError) or 'Timeout' in name:
        return 'timeout', True, retry_after
    if (isinstance(status, int) and 500 <= status < 600) or 'Connection' in name:
        return 'unavailable', True, retry_after
    return 'provider_error', isinstance(status, int) and 400 <= status <= 599, None


def request_failed(chat, exc, provider, reason, attempts):
    if isinstance(exc, SubscriptionLimit):
        return RequestFailed(str(exc))
    status = getattr(exc, 'status_code', None)
    if reason == 'invalid_payload' and is_deepseek_official(provider):
        return RequestFailed('模型接口拒绝了消息格式（HTTP 422）。本次生成未计费，请不要反复重试。')
    kind = {'context_limit': '模型输入上下文上限', 'tool_schema_rejected': '接口不接受本轮工具的参数定义'}.get(
        reason, f'接口返回 HTTP {status}' if isinstance(status, int) else
        '超时' if 'Timeout' in type(exc).__name__ else '连不上接口' if 'Connection' in type(exc).__name__ else type(exc).__name__)
    attempt_info = '未自动重试' if attempts == 1 else f'已尝试 {attempts} 条线路'
    charge = '本线路未产生按量费用' if is_subscription_route(provider) else '本线路按预留上限结算'
    return RequestFailed(f'请求失败，{attempt_info}。{charge}。（{kind}，模型 {provider.get("model")}；详情在 data/{chat.cfg.id}/provider-errors.jsonl）')


def _model_info(cand):
    p = cand['provider']
    return {'id': cand['id'], 'channel': cand['name'], 'model': p['model'], 'label': p.get('label') or p['model']}


def _pricing_summary(provider):
    if is_subscription_route(provider):
        return {'billing': 'subscription', 'rmb_budget': False}
    if provider.get('cny_per_call'):
        return {'billing': 'call', 'cny_per_call': format_cny(provider['cny_per_call'])}
    return {'billing': 'tokens', **{k: format_cny(provider.get(k, Decimal(0))) for k in TOKEN_PRICES}}


def _run_reserved_call(budget, model, messages, cfg, role, reservation, *, router=None, route_id=None, source='chat', run_id='',
                       request_id='', stopped=None, input_bytes=None, previous_usage=(None, None), accept_unknown_usage=False,
                       accounting=None, unknown_accounting='request-usage-unknown', **options):
    def failed(exc, *, late=False):
        kind, allow, retry_after = classify_provider_error(exc)
        if kind not in ('invalid_payload', 'subscription_limit') and messages_have_images(messages) and is_image_input_rejection(exc):
            kind, allow, retry_after = 'image_unsupported', True, None
        acct = (unknown_accounting if unknown_accounting != 'request-usage-unknown'
                else 'image-input-rejected' if kind == 'image_unsupported' else f'failover-{kind}')
        budget.settle_failure(reservation, cfg, exc, acct)
        if not late and router and route_id:
            try:
                router.record_failure(route_id, kind, exc, retry_after=retry_after, cfg=cfg,
                                      request_id=request_id or reservation, source=source, run_id=run_id)
            except Exception as record_exc:
                _LOG.warning('Could not save route failure statistics: %s', type(record_exc).__name__)
        return exc, kind, allow

    started = time.monotonic()
    response, _, error = complete_reserved_request(
        budget, model, messages, cfg, role, reservation, stopped=stopped, input_bytes=input_bytes, previous_usage=previous_usage,
        accounting=accounting, accept_unknown_usage=accept_unknown_usage, unknown_accounting=unknown_accounting, provider_failure=failed, **options)
    if error:
        return None, 0.0, error
    latency = round(time.monotonic() - started, 3)
    if response is not None and router and route_id:
        router.record_success(route_id, cfg.provider, latency)
    return response, latency, None


def settle_model_call(budget, model, messages, cfg, role, reservation, **kwargs):
    response, latency, error = _run_reserved_call(budget, model, messages, cfg, role, reservation, **kwargs)
    if error:
        raise error[0]
    return response, latency


class ModelRouter:
    """Durable cooldowns, explicit capability checks, authorized failover, and per-step dispatch."""

    def __init__(self, store, character_id, *, clock=None, models=None):
        self.store, self.character_id, self.clock = store, character_id, clock
        self.models = models
        self.path, self.turn = store.root / character_id / 'model-routing.json', threading.local()

    def _now(self):
        return _now_dt(self.clock)

    def primary_config(self, chat, role):
        cfg = chat.cfg
        limit = (cfg.autonomy or {}).get('max_input_tokens') if chat.turn.autonomy else None
        # Read the provider, tool limits and revision together with respect to sync_chat_model.
        with cfg.models.lock if cfg.models else nullcontext():
            cfg = replace(cfg, provider=dict(cfg.provider), tools=dict(cfg.tools) if cfg.tools else cfg.tools)
            if cfg.models and role != CHAT_MODEL_SLOT:
                try:
                    mid, name, provider = cfg.models.chosen(role)
                except SettingsError as exc:
                    raise RequestNotSent(str(exc)) from None
                self.turn.default_id = mid
                if mid != cfg.models.primary_id():
                    cfg.provider_name, cfg.provider = name, provider
                    cfg.max_output_tokens, tool_limit = cfg.models.output_for(provider, role)
                    if cfg.tools:
                        cfg.tools['max_output_tokens'] = tool_limit
                    if limit:
                        limit = min(limit, provider['max_input_tokens'])
        if limit:
            cfg.provider['max_input_tokens'] = limit
        self.turn.primary = role, cfg
        return cfg

    @staticmethod
    def _health_entry(state, provider):
        return state['candidates'].setdefault(billing_route_key(provider), {})

    def candidate_health(self, provider, state=None):
        if state is None:
            with self.store.mutex:
                state = read_routing_state(self.path)
        entry = self._health_entry(state, provider)
        until = _parse_iso(entry.get('cooldown_until'))
        cooling = bool(until and until > self._now())
        lats = [x for x in (entry.get('recent_latencies_ms') or []) if isinstance(x, (int, float))]
        return {'in_cooldown': cooling, 'cooldown_until': entry.get('cooldown_until') if cooling else None,
                'consecutive_failures': int(entry.get('consecutive_failures') or 0), 'last_success_at': entry.get('last_success_at') or '',
                'recent_failures': list(entry.get('recent_failures') or [])[-MAX_RECENT_FAILURES:],
                'avg_latency_ms': round(sum(lats) / len(lats)) if lats else None, 'last_latency_ms': lats[-1] if lats else None}

    def record_success(self, model_id, provider, latency_seconds):
        if not model_id:
            return
        with self.store.mutex:
            state = read_routing_state(self.path)
            entry = self._health_entry(state, provider)
            entry.update(consecutive_failures=0, cooldown_until=None, last_success_at=self._now().isoformat(),
                         recent_latencies_ms=[*(entry.get('recent_latencies_ms') or []), max(0, round(float(latency_seconds) * 1000))][-MAX_RECENT_LATENCIES:])
            try:
                save_routing_state(self.path, state)
            except OSError as exc:
                _LOG.warning('Could not save route success statistics: %s', type(exc).__name__)

    def record_failure(self, model_id, kind, exc, *, retry_after=None, cfg, request_id='', source='chat', run_id=''):
        if not model_id:
            return None
        status, detail = getattr(exc, 'status_code', None), _redact(getattr(exc, 'message', None) or exc)
        model = cfg.provider.get('model')
        try:
            self.store.append(f'{cfg.id}/provider-errors.jsonl', {
                'time': now(), 'model': model, 'candidate_id': model_id, 'channel': cfg.provider_name,
                'base_url': cfg.provider.get('base_url'), 'status': status, 'input_context_limit': kind == 'context_limit',
                'type': type(exc).__name__, 'detail': detail, 'request_id': str(request_id or ''), 'kind': source, 'run_id': run_id,
            })
            if kind == 'context_limit':
                self.store.append(f'{cfg.id}/memory/_agent/diagnostics.jsonl',
                                  {'time': now(), 'code': 'provider_input_context_limit', 'model': model, 'status': status})
        except (OSError, UserError):
            pass
        with self.store.mutex:
            state = read_routing_state(self.path)
            entry = self._health_entry(state, cfg.provider)
            now_dt = self._now()
            consec = int(entry.get('consecutive_failures') or 0) + 1
            entry.update(consecutive_failures=consec, recent_failures=[*(entry.get('recent_failures') or []), {
                'time': now_dt.isoformat(), 'kind': kind, 'status': status if isinstance(status, int) else None, 'detail': detail}][-MAX_RECENT_FAILURES:])
            if kind in COOLDOWN_KINDS:
                base = RATE_LIMIT_COOLDOWN_BASE_SECONDS if kind == 'rate_limit' else TRANSIENT_COOLDOWN_BASE_SECONDS
                secs = AUTH_COOLDOWN_SECONDS if kind == 'auth' else min(max(retry_after or 0, base * (2 ** min(consec - 1, 5))), MAX_COOLDOWN_SECONDS)
                entry['cooldown_until'] = (now_dt + timedelta(seconds=secs)).isoformat()
            save_routing_state(self.path, state)
            return entry.get('cooldown_until')

    def _candidate_cfg(self, base_cfg, candidate, role, tools, *, autonomy=False):
        primary_role, cfg = getattr(self.turn, 'primary', (role, base_cfg))
        provider = candidate.get('provider')
        output = (cfg.tools or {}).get('max_output_tokens', cfg.max_output_tokens) if tools is not None else cfg.max_output_tokens
        if provider is None or cfg.models is None:
            return replace(cfg, max_output_tokens=output) if tools is not None else cfg
        rev = provider.get('_settings_revision')
        if candidate.get('is_default') and role == primary_role and getattr(cfg, 'model_revision', None) == rev:
            extras = {k: provider[k] for k in ('_settings_revision', '_request_options') if k in provider and (k != '_settings_revision' or rev is not None)}
            provider = {**cfg.provider, **extras}
        else:
            if candidate['is_default'] and autonomy and (limit := (cfg.autonomy or {}).get('max_input_tokens')):
                provider = {**provider, 'max_input_tokens': min(limit, provider['max_input_tokens'])}
            plain, tool = cfg.models.output_for(provider, role)
            output = tool if tools is not None else plain
        return replace(cfg, provider=provider, provider_name=candidate['name'], max_output_tokens=output)

    def _candidates_for_role(self, cfg, role):
        if getattr(cfg, 'models', None) is not None:
            return cfg.models.authorized_candidates(role)
        name = cfg.provider_name or 'default'
        return [{'id': BUILTIN_PREFIX + name, 'name': name, 'provider': dict(cfg.provider), 'is_default': True, 'authorized': True, 'key_set': True}]

    def _ordered_candidates(self, cfg, role):
        candidates = self._candidates_for_role(cfg, role)
        default = next((c['id'] for c in candidates if c['is_default']), None)
        if default != getattr(self.turn, 'default_id', default):
            if role != CHAT_MODEL_SLOT:
                raise RequestNotSent('活动模型已变更，下次活动使用新设置。')
            self.turn.candidate_id = None
        self.turn.default_id = default
        preferred = (getattr(self.turn, 'override', None) or {}).get('id')
        active = getattr(self.turn, 'candidate_id', None)
        return sorted(candidates, key=lambda c: (c['id'] != preferred, c['id'] != active))

    def all_routes_cooling(self, chat, role):
        usable = [c for c in self._candidates_for_role(chat.cfg, role) if c.get('key_set')]
        with self.store.mutex:
            state = read_routing_state(self.path)
        return bool(usable) and not self.routes_ready(usable, state)

    def routes_ready(self, candidates, state):
        ready = [c['provider'] for c in candidates if not self.candidate_health(c['provider'], state)['in_cooldown']]
        return bool(ready) and (any(map(_local_endpoint, ready)) or _internet_connected())

    def inspect_state(self, cfg, budget, *, role=CHAT_MODEL_SLOT, actual_model=None, find_paused_task=None):
        cands, spend = self._candidates_for_role(cfg, role), budget.spend_by_route()
        default_item = next((c for c in cands if c['is_default']), cands[0] if cands else None)
        configured, override = _model_info(default_item) if default_item else None, getattr(self.turn, 'override', None)
        actual = actual_model or configured or {'id': '', 'channel': cfg.provider_name, 'model': cfg.provider.get('model', ''), 'label': ''}
        temp = bool(configured and actual['id'] != configured['id'])
        reason = 'failover' if temp else ''
        if override and override['id'] == actual['id']:
            reason = override['reason']
        active = {**actual, 'temporary': temp, 'reason': reason}
        with self.store.mutex:
            state = read_routing_state(self.path)
        if ledger_recovery.is_unverified(self.store.root):
            budget_info = {'verified': False, 'reason': 'ledger_unverified'}
        else:
            try:
                day_r, mon_r = budget.headroom()
                budget_info = {'verified': True, 'daily_room_cny': format_cny(day_r), 'monthly_room_cny': format_cny(mon_r)}
            except UserError:
                budget_info = {'verified': False, 'reason': 'ledger_unreadable'}
        rows = []
        for c in cands:
            p, mod = c['provider'], c['provider'].get('input_modalities')
            caps = {
                'protocol': p.get('protocol', 'openai'),
                'image': ('image' in mod) if isinstance(mod, list) and mod else 'unknown',
                'input_modalities': list(mod) if isinstance(mod, list) and mod else 'unknown',
                'thinking': p.get('thinking', 'enabled'),
                'max_input_tokens': int(p.get('max_input_tokens') or 0),
                'max_output_tokens': p.get('max_output_tokens'),
            }
            paid, _, pending = spend.get((billing_route_key(p), p['model']), (Decimal(0), 0, Decimal(0)))
            legacy = spend.get((token_calibration_key(c['name'], p), p['model']))
            if legacy:
                paid += legacy[0]
                pending += legacy[2]
            pricing = {**_pricing_summary(p), 'today_spend_cny': format_cny(paid), 'pending_cny': format_cny(pending)}
            rows.append({**_model_info(c), 'is_default': c['is_default'], 'authorized': True, 'key_set': c['key_set'],
                         'capabilities': caps, 'pricing': pricing,
                         'health': self.candidate_health(p, state)})
        return {'role': role, 'configured': configured, 'active': active, 'candidates': rows, 'budget': budget_info,
                'paused_task': find_paused_task() if find_paused_task else None}

    def _should_check_key(self, cfg, model, *, for_select=False):
        models = getattr(cfg, 'models', None)
        return models is not None and (callable(getattr_static(model, 'provider_client', None)) or (for_select and models.env_path.exists()))

    def invoke_tool(self, cfg, budget, model, args, *, role=CHAT_MODEL_SLOT, messages=None, tools=None,
                    actual_model=None, find_paused_task=None, autonomy=False, hold=None):
        action = args.get('action') if isinstance(args, dict) else None
        if action not in ('inspect', 'select', 'reset'):
            return 'swap_brain requires action: inspect, select, or reset.', '被拒绝', 'swap_brain'
        if action == 'inspect':
            return json.dumps(self.inspect_state(cfg, budget, role=role, actual_model=actual_model, find_paused_task=find_paused_task),
                              ensure_ascii=False, separators=(',', ':')), '成功', 'swap_brain'
        if action == 'reset':
            self.turn.override = self.turn.candidate_id = None
            return 'Temporary model override cleared; using the configured default model.', '成功', 'swap_brain'
        if not (mid := args.get('model_id').strip() if isinstance(args.get('model_id'), str) else ''):
            return 'select requires model_id from swap_brain(action="inspect").', '被拒绝', 'swap_brain'
        if (cand := next((c for c in self._candidates_for_role(cfg, role) if c['id'] == mid), None)) is None:
            return f'Model {mid!r} is not an authorized candidate for this role (having an API key does not grant authorization).', '被拒绝', 'swap_brain'
        try:
            reason, _ = self._prepare_candidate(cfg, budget, model, cand, role, messages, tools, select_only=True, autonomy=autonomy, hold=hold)
        except UserError as exc:
            return f'Cannot switch model: {exc}', '被拒绝', 'swap_brain'
        if reason:
            reason = PLAN_LOGIN if reason == 'plan_login' else reason
            return f'Model {mid!r} cannot be selected right now ({reason}).', '被拒绝', 'swap_brain'
        self.turn.override = {'id': mid, 'reason': str(args.get('reason') or '').strip()}
        return (f"Temporarily switched to authorized candidate {cand['id']} "
                f"({cand['provider'].get('model')}, channel {cand['name']}) for this turn. Long-term default is unchanged."), '成功', 'swap_brain'

    def _prepare_candidate(self, base_cfg, budget, model, candidate, role, messages, tools, *, autonomy=False, budget_preflight=False,
                           select_only=False, precomputed_tokens=None, ignore_cooldown=False,
                           media_dir=None, transcribe=None, hold=None, resolved_cfg=None):
        cfg = resolved_cfg or self._candidate_cfg(base_cfg, candidate, role, tools, autonomy=autonomy)
        mid = candidate['id']
        budget.require_verified()
        if cfg.models is not None:
            if not cfg.models.is_authorized(mid, role=role):
                return 'not_authorized', None
            if self._should_check_key(base_cfg, model, for_select=select_only) and not candidate.get('key_set', False):
                return ('plan_login' if cfg.provider.get('protocol') == PLAN_PROTOCOL else 'missing_key'), None
        if (health := self.candidate_health(cfg.provider))['in_cooldown'] and not ignore_cooldown:
            return f"in_cooldown:{health['cooldown_until']}", None
        history = self._candidate_messages(cfg.provider, messages)
        return prepare_request(cfg, budget, role, history, tools, is_default=candidate.get('is_default'),
                               budget_preflight=budget_preflight or select_only,
                               precomputed_tokens=precomputed_tokens if history is messages else None,
                               media_dir=None if select_only else media_dir, transcribe=transcribe, hold=hold)

    def alternatives(self, chat, role, messages, tools, *, wider_than=0):
        for c in self._ordered_candidates(chat.cfg, role)[1:]:
            if c['provider']['max_input_tokens'] > wider_than:
                _, prep = self._prepare_candidate(chat.cfg, chat.budget, chat.model, c, role, messages, tools,
                                                  budget_preflight=True, autonomy=chat.turn.autonomy)
                if prep:
                    yield prep[0], prep[3]

    def _candidate_messages(self, provider, messages):
        previous = getattr(self.turn, 'route_key', None)
        if messages and previous and billing_route_key(provider) != previous:
            messages = _portable_history(messages)
        boundary = getattr(self.turn, 'system_notice_boundary', None)
        if not messages or not boundary or (idx := next((i for i, r in enumerate(messages) if r is boundary[0]), None)) is None:
            return messages
        _, wake = boundary
        following = messages[idx + 1] if idx + 1 < len(messages) else None
        if requires_user_wake_after_system(provider):
            return [*messages[:idx + 1], wake, *messages[idx + 1:]] if following is None or following.get('role') != 'user' else messages
        return [*messages[:idx + 1], *messages[idx + 2:]] if following is wake else messages

    def reserve_for_turn(self, chat, role, messages, tools, *, tool_turn):
        candidates = self._ordered_candidates(chat.cfg, role)
        if not candidates:
            raise RequestNotSent('当前没有已授权的模型，未发送下一次请求。')
        first = self._candidate_cfg(chat.cfg, candidates[0], role, tools, autonomy=chat.turn.autonomy)
        cfg = planning_output(first, role, tool_turn=tool_turn)
        try:
            history = self._candidate_messages(cfg.provider, messages)
            return chat.budget.reserve(cfg, messages=history, tools=tools)[0]
        except BudgetExceeded:
            for alt_cfg, tokens in self.alternatives(chat, role, messages, tools):
                try:
                    cfg = planning_output(alt_cfg, role, tool_turn=tool_turn)
                    return chat.budget.reserve(cfg, estimated_input_tokens=tokens)[0]
                except BudgetExceeded:
                    continue
            raise

    def wake_tool_route_fits(self, chat, active_cfg, messages, tools):
        room = remaining_wake_budget(chat)
        if room is None:
            return True
        minimum = chat.budget.estimate_reserve_amount(replace(active_cfg, max_output_tokens=minimum_output_tokens(active_cfg.provider)),
                                                      messages=messages, tools=tools)
        if minimum <= 0 or room >= minimum:
            return True
        for c in self._candidates_for_role(chat.cfg, 'autonomy'):
            _, prep = self._prepare_candidate(chat.cfg, chat.budget, chat.model, c, 'autonomy', messages, tools, autonomy=chat.turn.autonomy)
            if not prep:
                continue
            cfg, _, outbound, inputs, _ = prep
            min_output = minimum_output_tokens(cfg.provider)
            output, _ = chat.budget.fit_request(cfg, min_output, messages=outbound, tools=tools,
                                                remaining_cny=room, estimated_input_tokens=inputs)
            if output >= min_output:
                return True
        return False

    def _check_dispatch(self, chat, autonomy, *, retry):
        paused_id = getattr(self.turn, 'paused_task_id', None)
        if ((not autonomy or paused_id) and chat.user_stop.is_set()) or (paused_id and chat.paused_tasks.is_paused_task_cancelled(paused_id)):
            raise ModelStopped(f'已停止：{chat.cfg.name} 这一轮还没有发出消息。')
        if chat.wait_for_composer and not chat.wait_for_composer():
            raise ModelStopped('已停止，未发送下一次模型请求。')
        if retry and autonomy and chat.bg and chat.bg.should_yield and chat.bg.should_yield():
            raise ModelStopped('Autonomous activity yielded before retry.')

    def dispatch_step(self, chat, *, role, messages, tools, request_id, autonomy, tool_turn, precomputed_tokens=None,
                      reservation=None, previous_usage=(None, None), prepare_step=None, record_attempt=None,
                      voice_listener=None):
        attempted, failed, hold = [], [], reservation
        subscription_only = False
        budget_err = prov_fail = not_sent_err = None
        try:
            chat.budget.totals()
            previous_route = getattr(self.turn, 'route_key', None)
            ordered = self._ordered_candidates(chat.cfg, role)
            has_real = self._should_check_key(chat.cfg, chat.model)
            run_id = str((chat.bg.run_id if chat.bg else '') or '') if autonomy else ''
            source = 'glance' if run_id.startswith('glance:') else 'autonomy' if run_id else 'chat'
            closing = autonomy and chat.turn.closing_wake
            online = not autonomy or not has_real or _internet_connected()
            for cand in ordered:
                cid = cand['id']
                if is_subscription_route(cand['provider']):
                    subscription_only = True
                elif subscription_only:
                    continue
                if not online and not _local_endpoint(cand['provider']):
                    failed.append((cid, 'offline'))
                    continue
                resolved = self._candidate_cfg(chat.cfg, cand, role, tools, autonomy=chat.turn.autonomy)
                route_key = billing_route_key(resolved.provider)
                same = route_key == previous_route if previous_route else cand['is_default']
                if closing and not same:
                    continue
                try:
                    reason, prep = self._prepare_candidate(chat.cfg, chat.budget, chat.model, cand, role, messages, tools, resolved_cfg=resolved,
                                                           precomputed_tokens=precomputed_tokens if same else None,
                                                           ignore_cooldown=not autonomy and cand is ordered[0],
                                                           media_dir=self.store.root / chat.cfg.id / 'media', transcribe=getattr(chat, 'voice_info', None))
                except RequestNotSent as exc:
                    not_sent_err = exc
                    failed.append((cid, 'not_sent'))
                    continue
                if reason:
                    failed.append((cid, reason))
                    continue
                cand_cfg, attempt_msgs, model_msgs, tokens, voice_listens = prep
                p = cand_cfg.provider
                # reasoning_field describes the response, so changing it cannot justify another paid attempt.
                route = (route_key, p.get('_request_options'), p.get('thinking'))
                if route in attempted:
                    continue
                self._check_dispatch(chat, autonomy, retry=bool(attempted or failed))
                try:
                    reserved = chat.budget.matching_hold(hold, cand_cfg)
                    if hold and reserved is None:
                        chat.budget.release_not_sent(hold)
                        hold = None
                    cand_cfg, reserve_tokens = fit_attempt_output(
                        chat, cand_cfg, role, model_msgs, tools, tool_turn=tool_turn, reserved=reserved,
                        input_tokens=tokens)
                    attempt_res, _ = chat.budget.reserve(cand_cfg, estimated_input_tokens=reserve_tokens, hold=hold)
                    hold = None
                except BudgetExceeded as exc:
                    failed.append((cid, 'budget_insufficient'))
                    budget_err = exc
                    continue
                try:
                    sent_bytes = prepare_step(attempt_msgs, model_msgs, p) if prepare_step else 0
                except BaseException:
                    chat.budget.release_not_sent(attempt_res)
                    raise
                chat.budget.mark_dispatched(attempt_res)
                attempted.append(route)
                previous_model = chat.turn.actual_model
                chat.turn.actual_model = _model_info({**cand, 'provider': p})
                opts = (dict(tools=tools, message_output=True, detail=True, max_tokens=cand_cfg.max_output_tokens)
                        if tool_turn else ({'detail': True} if chat.turn.regeneration_parent_message_id else {}))
                if not tool_turn and (uses_official_responses(p) or p.get('protocol') == PLAN_PROTOCOL):
                    opts['message_output'] = True
                sent = True
                try:
                    resp, lat, err = _run_reserved_call(
                        chat.budget, chat.model, model_msgs, cand_cfg, role, attempt_res, router=self, route_id=cid, source=source, run_id=run_id,
                        request_id=request_id, stopped=None if autonomy else chat.user_stop.is_set, input_bytes=sent_bytes or None,
                        previous_usage=previous_usage if tool_turn and same else (None, None), accept_unknown_usage=not tool_turn, **opts)
                    if resp is None and err is None:
                        sent = None  # Stop can return while the worker is still deciding whether to send.
                except RequestNotSent as exc:
                    sent = False
                    attempted.pop()
                    chat.turn.actual_model = previous_model
                    if closing or not autonomy or not has_real:
                        raise
                    if isinstance(exc, ModelConnectionFailed):
                        failed.append((cid, 'unavailable'))
                        online = _internet_connected()
                        if online or _local_endpoint(p):
                            self.record_failure(cid, 'unavailable', exc, cfg=cand_cfg, source=source, run_id=run_id)
                    elif len(ordered) == 1:
                        raise
                    else:
                        failed.append((cid, 'not_sent'))
                    continue
                finally:
                    if record_attempt:
                        record_attempt(model_msgs, cand_cfg, sent, tokens)
                if err:
                    exc, kind, allow = err
                    prov_fail = (kind, request_failed(chat, exc, cand_cfg.provider, kind, len(attempted)))
                    failed.append((cid, kind))
                    if closing or not autonomy or not allow:
                        break
                    continue
                if resp is None and not autonomy and chat.user_stop.is_set():
                    raise ModelStopped(f'已停止：{chat.cfg.name} 这一轮还没有发出消息。')
                if resp is not None and callable(voice_listener):
                    for message_id, media_id, call_id, replay, transcript in voice_listens:
                        try:
                            voice_listener(message_id, media_id, request_id, call_id, replay=replay, transcript=transcript)
                        except (OSError, UserError, ValueError) as exc:
                            _LOG.warning('Could not save voice receipt: %s', type(exc).__name__)
                if attempt_msgs is not messages:
                    messages[:] = attempt_msgs
                if (override := getattr(self.turn, 'override', None)) and override['id'] != cid:
                    self.turn.override = None
                self.turn.candidate_id, self.turn.route_key = cid, route_key
                return resp, cand_cfg, sent_bytes, lat, model_msgs, bool(previous_route and not same), tokens
        finally:
            if hold:
                chat.budget.release_not_sent(hold)
        if budget_err and all(reason == 'budget_insufficient' for _, reason in failed):
            raise budget_err
        if not_sent_err and all(reason == 'not_sent' for _, reason in failed):
            raise not_sent_err
        raise _dispatch_failure(chat, role, failed, prov_fail, resumable=autonomy and not closing)


def _dispatch_failure(chat, role, failed, prov_fail, *, resumable):
    failed_reasons = [{'id': cid, 'reason': reason} for cid, reason in failed]
    if prov_fail and prov_fail[0] == 'image_unsupported':
        if role == 'glance':
            chat.turn.transient_image_rejected = True
        err = RequestFailed('当前模型接口不接收这张图。已保留图片，没有改成纯文字重试。')
        err.chat_message = str(err)
    elif prov_fail:
        err = prov_fail[1]
    else:
        reasons = {reason for _, reason in failed}
        rtxt = ', '.join(f'{c}:{r}' for c, r in failed) or 'no_candidates'
        if 'plan_login' in reasons and reasons <= {'plan_login', 'missing_key'}:
            raise RequestNotSent(PLAN_LOGIN)
        if reasons == {'missing_key'}:
            raise RequestNotSent('本机 .env 缺少所选接口的 API Key，请按 README 填写。')
        if reasons == {'context_too_long'}:
            raise TooLong(f'所有授权候选模型均无法容纳当前必要上下文，未发送。（{rtxt}）')
        if reasons == {'video_unsupported'}:
            err = RequestFailed('当前模型协议不支持原生视频输入；请在模型设置切换到支持 Gemini 原生协议的模型。')
            err.chat_message = str(err)
        else:
            err = RequestFailed(f'当前没有可用的授权候选模型，已停止本次派发。（{rtxt}）')
            err.chat_message = ('当前没有可用的模型。请在模型设置检查授权和接口。' if failed_reasons and not _can_auto_resume(failed_reasons)
                                else '当前模型暂时不可用，可以稍后再点「请求回复」。')
    err.failed_candidates = failed_reasons
    err.all_candidates_unavailable = (resumable and not any(r == 'subscription_limit' for _, r in failed)
                                     and not all(r in TERMINAL_FAILURE_KINDS for _, r in failed))
    return err
