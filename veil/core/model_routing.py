"""G2-02: autonomous authorized model selection, bounded failover, cooldowns."""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
import logging
import re
import threading
import time
from veil.core.facts import (
    is_deepseek_official, is_openai_official, requires_user_wake_after_system, thinking_enabled,
)
from veil.core.agent_types import (
    BudgetExceeded, ModelStopped, RequestFailed, RequestNotSent, TooLong, UserError, format_cny, now,
)
from veil.core.model_client import call_model
from veil.core.model_settings import BUILTIN_PREFIX, SettingsError, output_capacity
from veil.paths import atomic_write_bytes
from veil.system import ledger_recovery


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

MAX_TOTAL_ATTEMPTS = 3
TRANSIENT_COOLDOWN_BASE_SECONDS = 60
RATE_LIMIT_COOLDOWN_BASE_SECONDS = 30
AUTH_COOLDOWN_SECONDS = 900
MAX_COOLDOWN_SECONDS = 1800
MAX_RECENT_FAILURES = 5
MAX_RECENT_LATENCIES = 10

CONTEXT_LIMIT_MARKERS = (
    'context_length_exceeded', 'maximum context length', 'context window exceeded',
    'prompt is too long', 'input token count exceeds', 'input tokens exceed',
    '上下文长度超过', '超过最大上下文', '输入 token 超过',
)

MODEL_ROUTING_TOOL = {
    'type': 'function',
    'function': {
        'name': 'model_routing',
        'description': (
            'Inspect current and actual model/channel, authorized candidates, capabilities, '
            'recent failures, cooldowns, latency and cost, or temporarily switch to an authorized '
            'candidate for this turn without changing the long-term default.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'action': {'type': 'string', 'enum': ['inspect', 'select', 'reset']},
                'model_id': {'type': 'string', 'maxLength': 80,
                             'description': 'Required for select: authorized candidate id from inspect.'},
                'reason': {'type': 'string', 'maxLength': 200,
                           'description': 'Optional brief reason for switching.'},
            },
            'required': ['action'],
            'additionalProperties': False,
        },
    },
}


def _now_dt(clock=None):
    if callable(clock):
        value = clock()
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.astimezone()
        return datetime.fromisoformat(str(value)).astimezone()
    return datetime.now().astimezone()


def _parse_iso(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo is not None else dt.astimezone()
    except ValueError:
        return None


def _redact(text):
    return re.sub(r'(sk-|Bearer\s+)[A-Za-z0-9._-]+', r'\1***', str(text or ''))[:400]


def _retry_after_seconds(exc):
    response = getattr(exc, 'response', None)
    headers = getattr(response, 'headers', None) if response is not None else None
    raw = headers.get('retry-after') if hasattr(headers, 'get') else None
    if raw is None and hasattr(headers, 'get'):
        raw = headers.get('Retry-After')
    if raw is None:
        raw = getattr(exc, 'retry_after', None)
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
        return value if value >= 0 else None
    except ValueError:
        return None


def _can_auto_resume(failures):
    # A clock tick cannot fix absent permissions, configuration or tool declarations.
    return not failures or any(
        item.get('reason', '') in ('rate_limit', 'timeout', 'unavailable')
        or str(item.get('reason', '')).startswith('in_cooldown:')
        for item in failures if isinstance(item, dict)
    )


def _is_tool_schema_rejection(status, detail):
    return status in (400, 429) and 'schema type field' in detail and 'functiondeclaration' in detail


def classify_provider_error(exc):
    """Return (kind, allow_failover, retry_after_seconds)."""
    if isinstance(exc, RequestNotSent):
        return 'not_sent', False, None
    if isinstance(exc, (UserError, KeyboardInterrupt, EOFError)):
        return 'local_stop', False, None
    status = getattr(exc, 'status_code', None)
    name = type(exc).__name__
    detail = str(getattr(exc, 'message', None) or exc)
    lowered = (str(getattr(exc, 'code', '') or '') + ' ' + detail).casefold()
    retry_after = _retry_after_seconds(exc)
    if status == 422 and 'failed to deserialize the json body into the target type' in lowered:
        return 'invalid_payload', False, None
    if any(marker in lowered for marker in CONTEXT_LIMIT_MARKERS):
        return 'context_limit', True, None
    if _is_tool_schema_rejection(status, lowered):
        return 'tool_schema_rejected', True, None
    if status in (401, 403) or name in ('AuthenticationError', 'PermissionDeniedError'):
        return 'auth', True, None
    if status == 429 or name == 'RateLimitError':
        return 'rate_limit', True, retry_after
    if status in (408, 504) or isinstance(exc, TimeoutError) or 'Timeout' in name:
        return 'timeout', True, retry_after
    if (isinstance(status, int) and 500 <= status < 600) or 'Connection' in name:
        return 'unavailable', True, retry_after
    return 'provider_error', isinstance(status, int) and 400 <= status < 600, None


def request_failed(chat, exc, provider, reason):
    status = getattr(exc, 'status_code', None)
    kind = (f'接口返回 HTTP {status}' if isinstance(status, int)
            else '超时' if 'Timeout' in type(exc).__name__
            else '连不上接口' if 'Connection' in type(exc).__name__ else type(exc).__name__)
    if reason == 'invalid_payload' and is_deepseek_official(provider):
        return RequestFailed('模型接口拒绝了消息格式（HTTP 422）。本次生成未计费，请不要反复重试。')
    if reason == 'context_limit':
        kind = '模型输入上下文上限'
    elif reason == 'tool_schema_rejected':
        kind = '接口不接受本轮工具的参数定义'
    return RequestFailed(f'请求失败，未自动重试；输入已保存，本次保留预留费用。（{kind}，'
                         f'模型 {provider.get("model")}；详情在 data/{chat.cfg.id}/provider-errors.jsonl）')

def capabilities_of(provider):
    """Summarize model settings for the inspection tool."""
    if not isinstance(provider, dict):
        return {'image': 'unknown', 'thinking': 'unknown',
                'max_input_tokens': 0, 'max_output_tokens': None}
    modalities = provider.get('input_modalities')
    if isinstance(modalities, list) and modalities:
        image = 'image' in modalities
    else:
        image = 'unknown'
    return {
        'image': image,
        'thinking': provider.get('thinking', 'enabled'),
        'max_input_tokens': int(provider.get('max_input_tokens') or 0),
        'max_output_tokens': provider.get('max_output_tokens'),
    }


def _model_info(candidate):
    provider = candidate['provider']
    return {'id': candidate['id'], 'channel': candidate['name'], 'model': provider['model'],
            'label': provider.get('label') or provider['model']}


def _without_reasoning(messages):
    # Preserve tool IDs and receipts, not provider-private continuation fields.
    return [{k: v for k, v in row.items() if k not in ('reasoning', 'reasoning_content')}
            if row.get('role') == 'assistant' else row for row in messages]


def messages_have_images(messages):
    for msg in messages or ():
        content = msg.get('content') if isinstance(msg, dict) else None
        if isinstance(content, list):
            if any(isinstance(part, dict) and part.get('type') == 'image_url' for part in content):
                return True
    return False


def is_image_input_rejection(exc):
    status = getattr(exc, 'status_code', None)
    detail = str(getattr(exc, 'message', None) or exc).casefold()
    mentions_image = any(term in detail for term in (
        'image', 'vision', 'multimodal', '图片', '图像', '视觉'))
    rejected = any(term in detail for term in (
        'not support', 'unsupported', 'does not support', 'invalid type', 'not allowed',
        'unrecognized', 'unknown content', 'not implemented'))
    return mentions_image and (status in (400, 413, 415, 422) or rejected)


def _pricing_summary(provider):
    if provider.get('cny_per_call'):
        return {'billing': 'call', 'cny_per_call': format_cny(provider['cny_per_call'])}
    return {
        'billing': 'tokens',
        'input_cny_per_million': format_cny(provider.get('input_cny_per_million', Decimal(0))),
        'cached_input_cny_per_million': format_cny(provider.get('cached_input_cny_per_million', Decimal(0))),
        'output_cny_per_million': format_cny(provider.get('output_cny_per_million', Decimal(0))),
    }


def settle_model_call(budget, model, messages, cfg, role, reservation, *,
                      router=None, route_id=None, source='chat', run_id='', request_id='',
                      stopped=None, input_bytes=None, previous_usage=(None, None),
                      accept_unknown_usage=False, accounting=None,
                      unknown_accounting='request-usage-unknown', **options):
    """Execute one reserved model call with uniform billing, error recording, and cooldown."""
    started = time.monotonic()
    try:
        response = call_model(model, messages, cfg, role, stopped=stopped, **options)
    except RequestNotSent:
        budget.release_not_sent(reservation)
        raise
    except (UserError, KeyboardInterrupt, EOFError):
        budget.settle_upper_bound(reservation, accounting=unknown_accounting)
        raise
    except Exception as exc:
        classified = classify_provider_error(exc)
        if classified[0] != 'invalid_payload' and is_image_input_rejection(exc) and messages_have_images(messages):
            classified = ('image_unsupported', True, None)
        kind = classified[0]
        if kind == 'invalid_payload' and is_deepseek_official(cfg.provider):
            budget.settle_rejected_payload(reservation)
        else:
            reason = (unknown_accounting if unknown_accounting != 'request-usage-unknown'
                      else 'image-input-rejected' if kind == 'image_unsupported' else f'failover-{kind}')
            budget.settle_upper_bound(reservation, accounting=reason)
        if router and route_id:
            router.record_provider_error(cfg, route_id, exc, request_id or reservation,
                                         source=source, run_id=run_id, classified=classified)
        exc._veil_classified = classified
        raise
    if response is None:
        budget.settle_upper_bound(reservation, accounting=unknown_accounting)
        return None, round(time.monotonic() - started, 3)
    try:
        budget.settle_response(reservation, cfg, response, input_bytes=input_bytes,
                               previous_usage=previous_usage, accounting=accounting,
                               accept_unknown_usage=accept_unknown_usage)
    except (KeyboardInterrupt, EOFError):
        budget.settle_upper_bound(reservation, accounting=unknown_accounting)
        raise
    except Exception as exc:
        exc._veil_post_response = True
        raise
    latency = round(time.monotonic() - started, 3)
    try:
        if router and route_id:
            router.record_success(route_id, latency)
    except Exception as exc:
        exc._veil_post_response = True
        raise
    return response, latency


class ModelRouter:
    """Durable cooldowns, candidate verification, bounded failover, and paused-task resume."""

    def __init__(self, store, character_id, *, clock=None):
        self.store = store
        self.character_id = character_id
        self.path = store.root / character_id / 'model-routing.json'
        self.clock = clock
        self.turn = threading.local()

    def primary_config(self, chat, role):
        """Activity settings belong to this turn, never to the shared character."""
        cfg = chat.cfg
        limit = (cfg.autonomy or {}).get('max_input_tokens') if chat.autonomy_mode else None
        if cfg.models and role != 'peter':
            try:
                model_id, name, provider = cfg.models.chosen(role)
            except SettingsError as exc:
                raise UserError(str(exc)) from None
            if model_id != cfg.models.primary_id():
                output, tool_output = cfg.models.output_for(provider, role)
                cfg = replace(cfg, provider_name=name, provider=provider, max_output_tokens=output,
                              tools={**cfg.tools, 'max_output_tokens': tool_output} if cfg.tools else cfg.tools)
                if role == 'autonomy' and limit:
                    limit = min(limit, provider['max_input_tokens'])
        if limit:
            cfg = replace(cfg, provider={**cfg.provider, 'max_input_tokens': limit})
        self.turn.primary = cfg
        return cfg

    def _now(self):
        return _now_dt(self.clock)

    def candidate_health(self, model_id, state=None):
        if state is None:
            with self.store.mutex:
                state = read_routing_state(self.path)
        entry = dict(state['candidates'].get(model_id) or {})
        now_dt = self._now()
        until = _parse_iso(entry.get('cooldown_until'))
        in_cooldown = bool(until and until > now_dt)
        latencies = [x for x in (entry.get('recent_latencies_ms') or []) if isinstance(x, (int, float))]
        avg_ms = round(sum(latencies) / len(latencies)) if latencies else None
        return {
            'in_cooldown': in_cooldown,
            'cooldown_until': entry.get('cooldown_until') if in_cooldown else None,
            'cooldown_reason': entry.get('cooldown_reason') if in_cooldown else '',
            'consecutive_failures': int(entry.get('consecutive_failures') or 0),
            'last_error_kind': entry.get('last_error_kind') or '',
            'last_failure_at': entry.get('last_failure_at') or '',
            'last_success_at': entry.get('last_success_at') or '',
            'recent_failures': list(entry.get('recent_failures') or [])[-MAX_RECENT_FAILURES:],
            'avg_latency_ms': avg_ms,
            'last_latency_ms': latencies[-1] if latencies else None,
        }

    def record_success(self, model_id, latency_seconds):
        if not model_id:
            return
        with self.store.mutex:
            state = read_routing_state(self.path)
            entry = dict(state['candidates'].get(model_id) or {})
            entry['consecutive_failures'] = 0
            entry['cooldown_until'] = None
            entry['cooldown_reason'] = ''
            entry['last_success_at'] = self._now().isoformat()
            latencies = list(entry.get('recent_latencies_ms') or [])
            latencies.append(max(0, round(float(latency_seconds) * 1000)))
            entry['recent_latencies_ms'] = latencies[-MAX_RECENT_LATENCIES:]
            state['candidates'][model_id] = entry
            try:
                save_routing_state(self.path, state)
            except OSError as exc:
                # A routing statistic cannot discard an already received, settled response.
                # Leave the existing cooldown file intact; failures and budget checks remain strict.
                logging.getLogger(__name__).warning('Could not save route success statistics: %s',
                                                    type(exc).__name__)

    def record_failure(self, model_id, kind, exc, *, set_cooldown=True, retry_after=None):
        if not model_id:
            return None
        with self.store.mutex:
            state = read_routing_state(self.path)
            entry = dict(state['candidates'].get(model_id) or {})
            now_dt = self._now()
            consecutive = int(entry.get('consecutive_failures') or 0) + 1
            entry['consecutive_failures'] = consecutive
            entry['last_error_kind'] = kind
            entry['last_failure_at'] = now_dt.isoformat()
            status = getattr(exc, 'status_code', None)
            failures = list(entry.get('recent_failures') or [])
            failures.append({
                'time': now_dt.isoformat(),
                'kind': kind,
                'status': status if isinstance(status, int) else None,
                'detail': _redact(getattr(exc, 'message', None) or exc),
            })
            entry['recent_failures'] = failures[-MAX_RECENT_FAILURES:]
            cooldown_until = entry.get('cooldown_until')
            if set_cooldown and kind in ('rate_limit', 'timeout', 'unavailable', 'auth'):
                if kind == 'auth':
                    seconds = AUTH_COOLDOWN_SECONDS
                else:
                    delay = RATE_LIMIT_COOLDOWN_BASE_SECONDS if kind == 'rate_limit' else TRANSIENT_COOLDOWN_BASE_SECONDS
                    base = delay * (2 ** min(consecutive - 1, 5))
                    seconds = min(max(retry_after or 0, base), MAX_COOLDOWN_SECONDS)
                until_dt = now_dt + timedelta(seconds=seconds)
                cooldown_until = until_dt.isoformat()
                entry['cooldown_until'] = cooldown_until
                entry['cooldown_reason'] = kind
            state['candidates'][model_id] = entry
            save_routing_state(self.path, state)
            return cooldown_until

    def _today_spend_by_model(self, budget):
        totals = {}
        try:
            day = budget.clock()[:10]
            rows = budget.store.read_incremental('costs.jsonl')
        except (OSError, UserError, ValueError, TypeError):
            return totals
        reserves = {row['id']: row for row in rows if row.get('type') == 'reserve' and row.get('id')}
        settles = {row['id']: row for row in rows if row.get('type') == 'settle' and row.get('id')}
        for rid, res in reserves.items():
            if not str(res.get('period') or '').startswith(day):
                continue
            model = str(res.get('model') or '')
            if not model:
                continue
            amt = Decimal((settles.get(rid) or res)['amount'])
            totals[model] = totals.get(model, Decimal(0)) + amt
        return totals

    def _candidate_cfg(self, chat, candidate, role, tools):
        cfg = getattr(self.turn, 'primary', chat.cfg)
        if not candidate['is_default']:
            provider = candidate['provider']
            plain, tool = cfg.models.output_for(provider, role)
            return replace(cfg, provider=provider, provider_name=candidate['name'],
                           max_output_tokens=tool if tools is not None else plain)
        if tools is None:
            return cfg
        return replace(cfg, max_output_tokens=(cfg.tools or {}).get('max_output_tokens', cfg.max_output_tokens))

    def verify_candidate(self, chat, candidate, *, role, messages, tools, check_key=True,
                         precomputed_tokens=None, dispatch=False):
        """Re-verify ledger, authorization, key, cooldown, context fit, and budget."""
        # 1. Ledger integrity: never dispatch when ledger cannot be verified.
        chat.budget._require_verified()

        model_id = candidate['id']
        models = getattr(chat.cfg, 'models', None)
        # 2. Re-check live authorization (having a key != authorized; revoked immediately rejected).
        if models is not None and not models.is_authorized(model_id, role=role):
            return False, 'not_authorized', None, None
        # 3. API key check (when ModelSettings manages keys).
        if models is not None and check_key and not candidate.get('key_set', False):
            return False, 'missing_key', None, None
        # 4. Cooldown check (persisted across restarts; no paid probing).
        health = self.candidate_health(model_id)
        if health['in_cooldown']:
            return False, f"in_cooldown:{health['cooldown_until']}", None, None
        # 5. Necessary context fit. Send requested tools without using a manually registered flag.
        cand_cfg = self._candidate_cfg(chat, candidate, role=role, tools=tools)
        if (not candidate.get('is_default') and messages_have_images(messages)
                and capabilities_of(cand_cfg.provider)['image'] is False):
            return False, 'image_unsupported', None, None
        tokens = precomputed_tokens
        if tokens is None and messages is not None:
            tokens = chat.budget.input_tokens(cand_cfg, messages, tools)
        if tokens is not None and tokens > cand_cfg.provider['max_input_tokens']:
            return False, 'context_too_long', None, None
        # Preflight has no reservation. Dispatch instead fits the actual payload, crediting its own hold.
        if not dispatch:
            planned = self.planning_output(cand_cfg, role, tool_turn=tools is not None or role == 'autonomy')
            needed = chat.budget.estimate_reserve_amount(planned, estimated_input_tokens=tokens)
            try:
                chat.budget.check_room(needed)
            except BudgetExceeded:
                return False, 'budget_insufficient', None, None
        return True, '', cand_cfg, tokens

    def _candidates_for_role(self, chat, role):
        models = getattr(chat.cfg, 'models', None)
        if models is None:
            return [{
                'id': BUILTIN_PREFIX + (chat.cfg.provider_name or 'default'),
                'name': chat.cfg.provider_name or 'default',
                'provider': dict(chat.cfg.provider),
                'is_default': True,
                'authorized': True,
                'key_set': True,
            }]
        return models.authorized_candidates(role)

    def all_routes_cooling(self, chat, role):
        usable = [item for item in self._candidates_for_role(chat, role) if item.get('key_set')]
        with self.store.mutex:
            state = read_routing_state(self.path)
        return bool(usable) and all(self.candidate_health(item['id'], state)['in_cooldown'] for item in usable)

    def inspect_state(self, chat, *, role='peter'):
        candidates = self._candidates_for_role(chat, role)
        spend_map = self._today_spend_by_model(chat.budget)
        default_item = next((c for c in candidates if c['is_default']), candidates[0] if candidates else None)
        override = getattr(self.turn, 'override', None)
        configured = _model_info(default_item) if default_item else None
        if override:
            active = {k: v for k, v in override.items() if k != 'provider'}
        else:
            actual = chat.last_actual_model or configured or {
                'id': '', 'channel': chat.cfg.provider_name, 'model': chat.cfg.provider.get('model', ''), 'label': ''}
            temporary = bool(configured and actual['id'] != configured['id'])
            active = {**actual, 'temporary': temporary, 'reason': 'failover' if temporary else ''}
        with self.store.mutex:
            state = read_routing_state(self.path)
        rows = []
        for item in candidates:
            provider = item['provider']
            model_name = provider.get('model', '')
            rows.append({
                **_model_info(item),
                'is_default': item['is_default'],
                'authorized': True,
                'key_set': item['key_set'],
                'capabilities': capabilities_of(provider),
                'pricing': {**_pricing_summary(provider),
                            'today_spend_cny': format_cny(spend_map.get(model_name, Decimal(0)))},
                'health': self.candidate_health(item['id'], state),
            })
        try:
            if ledger_recovery.is_unverified(chat.store.root):
                budget_info = {'verified': False, 'reason': 'ledger_unverified'}
            else:
                day_room, month_room = chat.budget.headroom()
                budget_info = {'verified': True, 'daily_room_cny': format_cny(day_room),
                               'monthly_room_cny': format_cny(month_room)}
        except UserError:
            budget_info = {'verified': False, 'reason': 'ledger_unreadable'}
        return {
            'role': role,
            'configured': configured,
            'active': active,
            'candidates': rows,
            'budget': budget_info,
            'paused_task': chat.paused_tasks.find(state),
        }

    def _should_check_key(self, chat, *, for_select=False):
        models = getattr(chat.cfg, 'models', None)
        if models is None:
            return False
        if getattr(chat.model, '__qualname__', '').startswith('make_model.'):
            return True
        return bool(for_select and models.env_path.exists())

    def invoke_tool(self, chat, args, *, role='peter', messages=None, tools=None):
        if not isinstance(args, dict) or args.get('action') not in ('inspect', 'select', 'reset'):
            return 'model_routing requires action: inspect, select, or reset.', '被拒绝', 'model_routing'
        action = args['action']
        if action == 'inspect':
            data = self.inspect_state(chat, role=role)
            return json.dumps(data, ensure_ascii=False, separators=(',', ':')), '成功', 'model_routing'
        if action == 'reset':
            self.turn.override = None
            self.turn.candidate_id = None
            return 'Temporary model override cleared; using the configured default model.', '成功', 'model_routing'
        model_id = args.get('model_id')
        if not isinstance(model_id, str) or not model_id.strip():
            return 'select requires model_id from model_routing(action="inspect").', '被拒绝', 'model_routing'
        model_id = model_id.strip()
        candidates = self._candidates_for_role(chat, role)
        candidate = next((c for c in candidates if c['id'] == model_id), None)
        if candidate is None:
            return (f'Model {model_id!r} is not an authorized candidate for this role '
                    '(having an API key does not grant authorization).'), '被拒绝', 'model_routing'
        try:
            ok, reason, _, _ = self.verify_candidate(
                chat, candidate, role=role, messages=messages, tools=tools,
                check_key=self._should_check_key(chat, for_select=True),
            )
        except UserError as exc:
            return f'Cannot switch model: {exc}', '被拒绝', 'model_routing'
        if not ok:
            return f'Model {model_id!r} cannot be selected right now ({reason}).', '被拒绝', 'model_routing'
        reason_text = str(args.get('reason') or '').strip()[:200]
        self.turn.override = {**_model_info(candidate), 'provider': candidate['provider'],
                              'temporary': True, 'reason': reason_text}
        return (f"Temporarily switched to authorized candidate {candidate['id']} "
                f"({candidate['provider'].get('model')}, channel {candidate['name']}) for this turn. "
                'Long-term default is unchanged.'), '成功', 'model_routing'

    def _ordered_candidates(self, chat, role, active_candidate_id=None):
        candidates = self._candidates_for_role(chat, role)
        override = getattr(self.turn, 'override', None)
        preferred = override['id'] if override else None
        return sorted(candidates, key=lambda c: (c['id'] != preferred, c['id'] != active_candidate_id))

    @staticmethod
    def _output_capacity(cfg, role, tool_turn):
        models = getattr(cfg, 'models', None)
        if models is None:
            return None, None
        return output_capacity(cfg.provider, models.data, role, tool_turn)

    @staticmethod
    def _share_foreground_budget(chat):
        notices = getattr(chat, 'user_notices', None)
        return any(manager and manager.active_context()
                   for manager in (getattr(notices, 'subagents', None), getattr(notices, 'host_jobs', None)))

    def planning_output(self, cfg, role, *, tool_turn):
        # Reserve this provisional minimum before fitting the finalized request.
        ceiling, _ = self._output_capacity(cfg, role, tool_turn)
        return replace(cfg, max_output_tokens=1) if ceiling else cfg

    def _fit_attempt_output(self, chat, cfg, role, model_messages, tools, *, tool_turn, reserved, input_tokens,
                            short_receipt=False):
        ceiling, window = self._output_capacity(cfg, role, tool_turn or tools is not None)
        thinking_wake = (role == 'autonomy' and tool_turn and not is_openai_official(cfg.provider)
                         and thinking_enabled(cfg.provider))
        short_receipt = short_receipt or (thinking_wake and tools is None)
        if short_receipt:
            ceiling = min(ceiling if ceiling is not None else cfg.max_output_tokens, 512)
        if ceiling is None:
            ceiling = cfg.max_output_tokens
        wake_room = None
        wake_id = getattr(chat, 'autonomy_run_id', None)
        run_budget = getattr(chat, 'autonomy_run_budget', None)
        if role == 'autonomy' and tools is not None and run_budget is not None and wake_id:
            wake_room = run_budget - chat.budget.wake_cost(cfg.id, wake_id)
        share = 2 if role == 'peter' and self._share_foreground_budget(chat) else 1
        tokens = chat.budget.fit_output(cfg, ceiling, messages=model_messages, tools=tools,
                                        reserved=reserved or Decimal(0), wake_room=wake_room, estimated_input_tokens=input_tokens,
                                        context_window=window, output_budget_divisor=share)
        if tokens < 1:
            raise BudgetExceeded('当前金额预算不足以支付本次输入及生成，未发送。')
        # Tight thinking wakes must leave room for actual text or complete tool arguments.
        if thinking_wake and (tokens <= 4096 or getattr(self.turn, 'autonomy_no_thinking', False)):
            self.turn.autonomy_no_thinking = True  # Do not re-enable thinking within the tool exchange.
            cfg = replace(cfg, provider={**cfg.provider, 'thinking': 'disabled'})
        return replace(cfg, max_output_tokens=tokens)

    def record_provider_error(self, cand_cfg, cand_id, exc, request_id, *, source, run_id='', classified=None):
        kind, _, retry_after = classified or classify_provider_error(exc)
        status = getattr(exc, 'status_code', None)
        detail = str(getattr(exc, 'message', None) or exc)
        input_limit = kind == 'context_limit'
        try:
            self.store.append(f'{cand_cfg.id}/provider-errors.jsonl', {
                'time': now(), 'model': cand_cfg.provider.get('model'),
                'candidate_id': cand_id, 'channel': cand_cfg.provider_name,
                'base_url': cand_cfg.provider.get('base_url'), 'status': status,
                'input_context_limit': input_limit,
                'type': type(exc).__name__, 'detail': _redact(detail),
                'request_id': str(request_id or ''), 'kind': source, 'run_id': run_id,
            })
            if input_limit:
                self.store.append(f'{cand_cfg.id}/memory/_agent/diagnostics.jsonl', {
                    'time': now(), 'code': 'provider_input_context_limit',
                    'model': cand_cfg.provider.get('model'), 'status': status,
                })
        except (OSError, UserError):
            pass
        self.record_failure(cand_id, kind, exc,
                            set_cooldown=kind in ('rate_limit', 'timeout', 'unavailable', 'auth'),
                            retry_after=retry_after)

    def alternatives(self, chat, role, messages, tools, *, wider_than=0):
        for candidate in self._candidates_for_role(chat, role):
            if candidate['is_default'] or candidate['provider']['max_input_tokens'] <= wider_than:
                continue
            ok, _, cfg, tokens = self.verify_candidate(
                chat, candidate, role=role, tools=tools,
                messages=self._candidate_messages(chat, candidate, messages),
                check_key=self._should_check_key(chat))
            if ok:
                yield cfg, tokens

    def _candidate_messages(self, chat, candidate, messages):
        boundary = getattr(self.turn, 'system_notice_boundary', None)
        if not boundary:
            return messages
        notice, wake = boundary
        index = next((i for i, row in enumerate(messages) if row is notice), None)
        if index is None:
            return messages
        following = messages[index + 1] if index + 1 < len(messages) else None
        provider = getattr(self.turn, 'primary', chat.cfg).provider if candidate.get('is_default') else candidate['provider']
        if requires_user_wake_after_system(provider):
            if following is None or following.get('role') != 'user':
                return [*messages[:index + 1], wake, *messages[index + 1:]]
        elif following is wake:
            return [*messages[:index + 1], *messages[index + 2:]]
        return messages

    def reserve_for_turn(self, chat, context):
        tools, messages, role = context.tool_schema, context.messages, context.role
        cfg = self._candidate_cfg(chat, {'is_default': True}, role, tools)
        planned = self.planning_output(cfg, role, tool_turn=tools is not None)
        try:
            return chat.budget.reserve(planned, messages=messages, tools=tools)[0]
        except BudgetExceeded:
            for cfg, tokens in self.alternatives(chat, role, messages, tools):
                plan = self.planning_output(cfg, role, tool_turn=tools is not None)
                try:
                    return chat.budget.reserve(plan, estimated_input_tokens=tokens)[0]
                except BudgetExceeded:
                    continue
            raise

    def wake_tool_route_fits(self, chat, messages, tools, room):
        for candidate in self._candidates_for_role(chat, 'autonomy'):
            candidate_messages = self._candidate_messages(chat, candidate, messages)
            ok, _, cfg, tokens = self.verify_candidate(
                chat, candidate, role='autonomy', messages=candidate_messages, tools=tools,
                check_key=self._should_check_key(chat), dispatch=True)
            if ok and chat.budget.fit_output(cfg, 1, messages=candidate_messages, tools=tools,
                                             wake_room=room, estimated_input_tokens=tokens):
                return True
        return False

    def dispatch_step(self, chat, *, role, messages, tools, request_id, autonomy,
                      tool_turn, precomputed_tokens=None, reservation=None,
                      previous_usage=(None, None), short_receipt=False,
                      transform_messages=None, prepare_step=None):
        """Dispatch one model step with bounded failover and independent billing."""
        active_candidate_id = getattr(self.turn, 'candidate_id', None)
        previous_id = (chat.last_actual_model or {}).get('id')
        chat.budget._require_verified()
        chat.budget.totals()

        ordered = self._ordered_candidates(chat, role, active_candidate_id=active_candidate_id)
        if short_receipt:
            ordered = [c for c in ordered if c['id'] == active_candidate_id]
        has_real_models = self._should_check_key(chat)
        total_attempts = 0
        budget_error = provider_error = failed_kind = None
        failed_reasons = []
        hold = reservation
        try:
            for candidate in ordered:
                if total_attempts >= MAX_TOTAL_ATTEMPTS:
                    break
                cand_id = candidate['id']
                same = cand_id == previous_id if previous_id else candidate.get('is_default')
                candidate_messages = self._candidate_messages(chat, candidate, messages)
                attempt_messages = _without_reasoning(candidate_messages) if tool_turn and not same else candidate_messages
                ok, reason, cand_cfg, tokens = self.verify_candidate(
                    chat, candidate, role=role, messages=attempt_messages, tools=tools,
                    check_key=has_real_models,
                    precomputed_tokens=precomputed_tokens if same and attempt_messages is messages else None,
                    dispatch=True,
                )
                if not ok:
                    failed_reasons.append({'id': cand_id, 'reason': reason})
                    continue

                model_messages = transform_messages(attempt_messages) if transform_messages else attempt_messages
                if model_messages != attempt_messages:
                    tokens += (chat.budget.input_tokens(cand_cfg, model_messages, tools)
                               - chat.budget.input_tokens(cand_cfg, attempt_messages, tools))
                    if tokens > cand_cfg.provider['max_input_tokens']:
                        failed_reasons.append({'id': cand_id, 'reason': 'context_too_long'})
                        continue
                paused_id = getattr(self.turn, 'paused_task_id', None)
                if ((not autonomy or paused_id) and chat.user_stop.is_set()
                        or (paused_id and chat.paused_tasks.is_paused_task_cancelled(paused_id))):
                    raise ModelStopped(f'已停止：{chat.cfg.name} 这一轮还没有发出消息。')
                if total_attempts > 0 and autonomy and chat.autonomy_should_yield and chat.autonomy_should_yield():
                    raise ModelStopped('Autonomous activity yielded before retry.')

                try:
                    reserved = chat.budget.matching_hold(hold, cand_cfg)
                    if hold and reserved is None:
                        chat.budget.release_not_sent(hold)
                        hold = None
                    cand_cfg = self._fit_attempt_output(chat, cand_cfg, role, model_messages, tools,
                                                        tool_turn=tool_turn, reserved=reserved, input_tokens=tokens,
                                                        short_receipt=short_receipt)
                    attempt_res = (chat.budget.ensure_reserve(hold, cand_cfg, estimated_input_tokens=tokens)
                                   if hold else chat.budget.reserve(cand_cfg, estimated_input_tokens=tokens)[0])
                    hold = None
                except BudgetExceeded as exc:
                    failed_reasons.append({'id': cand_id, 'reason': 'budget_insufficient'})
                    budget_error = exc
                    continue

                try:
                    sent_bytes = prepare_step(attempt_messages, model_messages, cand_cfg) if prepare_step else 0
                    chat.budget.mark_dispatched(attempt_res)
                except BaseException:
                    chat.budget.release_not_sent(attempt_res)
                    raise
                total_attempts += 1
                run_id = str(getattr(chat, 'autonomy_run_id', '') or '') if autonomy else ''
                source = 'glance' if run_id.startswith('glance:') else 'autonomy' if run_id else 'chat'
                options = dict(tools=tools, message_output=True, detail=True,
                               max_tokens=cand_cfg.max_output_tokens) if tool_turn else {}
                try:
                    response, latency = settle_model_call(
                        chat.budget, chat.model, model_messages, cand_cfg, role, attempt_res,
                        router=self, route_id=cand_id, source=source, run_id=run_id, request_id=request_id,
                        stopped=None if autonomy else chat.user_stop.is_set,
                        input_bytes=sent_bytes or None,
                        previous_usage=previous_usage if tool_turn and same else (None, None),
                        accept_unknown_usage=not tool_turn, **options)
                    if response is None and not autonomy and chat.user_stop.is_set():
                        raise ModelStopped(f'已停止：{chat.cfg.name} 这一轮还没有发出消息。')
                except RequestNotSent:
                    total_attempts -= 1
                    if short_receipt or not has_real_models or len(ordered) == 1:
                        raise
                    failed_reasons.append({'id': cand_id, 'reason': 'not_sent'})
                    continue
                except (UserError, KeyboardInterrupt, EOFError):
                    raise
                except Exception as exc:
                    if getattr(exc, '_veil_post_response', False):
                        raise
                    kind, allow_failover, _ = getattr(exc, '_veil_classified', classify_provider_error(exc))
                    provider_error = request_failed(chat, exc, cand_cfg.provider, kind)
                    failed_kind = kind
                    failed_reasons.append({'id': cand_id, 'reason': kind})
                    if short_receipt or not allow_failover:
                        break
                else:
                    if attempt_messages is not messages:
                        messages[:] = attempt_messages
                    chat.last_actual_model = _model_info(candidate)
                    self.turn.candidate_id = cand_id
                    switched = bool(previous_id and previous_id != cand_id)
                    return response, cand_cfg, sent_bytes, latency, model_messages, switched

        finally:
            if hold:
                chat.budget.release_not_sent(hold)

        reasons = {item['reason'] for item in failed_reasons}
        if budget_error and reasons == {'budget_insufficient'}:
            raise budget_error
        if failed_kind == 'image_unsupported':
            if role == 'glance':
                chat.last_transient_image_rejected = True
            err = RequestFailed('当前模型接口不接收这张图。已保留图片，没有改成纯文字重试。')
            err.chat_message = str(err)
        elif provider_error:
            err = provider_error
        else:
            reasons_text = ', '.join(f"{r['id']}:{r['reason']}" for r in failed_reasons) or 'no_candidates'
            if reasons == {'missing_key'}:
                raise RequestNotSent('本机 .env 缺少所选接口的 API Key，请按 README 填写。')
            if reasons == {'budget_insufficient'}:
                raise BudgetExceeded(f'所有授权候选模型均超出当前预算上限，未发送。（{reasons_text}）')
            if reasons == {'context_too_long'}:
                raise TooLong(f'所有授权候选模型均无法容纳当前必要上下文，未发送。（{reasons_text}）')
            err = RequestFailed(f'当前没有可用的授权候选模型，已停止本次派发。（{reasons_text}）')
            if failed_reasons and not _can_auto_resume(failed_reasons):
                err.chat_message = '当前没有可用的模型。请在模型设置检查授权和接口。'
            else:
                err.chat_message = '当前模型暂时不可用，可以稍后再点「请求回复」。'
        err.failed_candidates = failed_reasons
        if total_attempts == MAX_TOTAL_ATTEMPTS:
            err.chat_message = '\u5df2\u8bd5\u8fc7\u4e09\u6761\u6a21\u578b\u7ebf\u8def\uff0c\u672c\u8f6e\u5df2\u505c\u6b62\u3002' + str(err)
        err.all_candidates_unavailable = not short_receipt and total_attempts < MAX_TOTAL_ATTEMPTS and not (
            failed_reasons and all(r.get('reason') in ('provider_error', 'image_unsupported', 'invalid_payload')
                                    for r in failed_reasons)
        )
        raise err
