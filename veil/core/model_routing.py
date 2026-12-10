"""G2-02: autonomous authorized model selection, bounded failover, cooldowns, and paused-task resume."""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
import re
import threading
import time
import uuid

from veil.chat.request_context import (
    conservative_token_ratio, estimate_request_tokens, image_tokens_for_provider,
)
from veil.core.agent_types import (
    BudgetExceeded, ModelStopped, RequestFailed, RequestNotSent, TooLong, UserError, format_cny, now,
)
from veil.core.model_settings import BUILTIN_PREFIX
from veil.paths import atomic_write_bytes
from veil.system import ledger_recovery

MAX_TOTAL_ATTEMPTS = 4
MAX_CANDIDATE_RETRIES = 1
MAX_TOTAL_WAIT_SECONDS = 8.0
DEFAULT_RETRY_BASE_SECONDS = 0.5
TRANSIENT_COOLDOWN_BASE_SECONDS = 60
RATE_LIMIT_COOLDOWN_BASE_SECONDS = 30
AUTH_COOLDOWN_SECONDS = 900
MAX_COOLDOWN_SECONDS = 1800
MAX_RECENT_FAILURES = 5
MAX_RECENT_LATENCIES = 10
DEFAULT_MAX_RESUME_ATTEMPTS = 3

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
    """Return (kind, retryable_same_candidate, allow_failover, retry_after_seconds)."""
    if isinstance(exc, (BudgetExceeded, TooLong, ModelStopped, KeyboardInterrupt, EOFError)):
        return 'local_stop', False, False, None
    if isinstance(exc, RequestNotSent):
        return 'not_sent', False, False, None
    if isinstance(exc, UserError):
        return 'local_stop', False, False, None
    status = getattr(exc, 'status_code', None)
    name = type(exc).__name__
    detail = str(getattr(exc, 'message', None) or exc)
    lowered = (str(getattr(exc, 'code', '') or '') + ' ' + detail).casefold()
    retry_after = _retry_after_seconds(exc)
    if any(marker in lowered for marker in CONTEXT_LIMIT_MARKERS):
        return 'context_limit', False, True, None
    if _is_tool_schema_rejection(status, lowered):
        return 'tool_schema_rejected', False, True, None
    if status in (401, 403) or name in ('AuthenticationError', 'PermissionDeniedError'):
        return 'auth', False, True, None
    if status == 429 or name == 'RateLimitError':
        return 'rate_limit', True, True, retry_after
    if status in (408, 504) or isinstance(exc, TimeoutError) or 'Timeout' in name:
        return 'timeout', True, True, retry_after
    if (isinstance(status, int) and 500 <= status < 600) or 'Connection' in name:
        return 'unavailable', True, True, retry_after
    return 'provider_error', False, False, None


def request_failed(chat, exc, request_id='', autonomy=False, *, provider=None, log_error=True):
    """Ticket 135: say which kind of provider failure it was and keep the provider's own words
    in a local file (keys redacted) so a wrong relay setting can be diagnosed.

    Ticket 432: also record the request id and the wake id, so a failure can be
    joined to the turn that caused it instead of being guessed from its time.
    The wake id is taken only from a request that really is autonomous: a chat
    request must never inherit the run id that happens to be set right now."""
    provider = chat.cfg.provider if provider is None else provider
    status = getattr(exc, 'status_code', None)
    kind = (f'接口返回 HTTP {status}' if isinstance(status, int)
            else '超时' if 'Timeout' in type(exc).__name__
            else '连不上接口' if 'Connection' in type(exc).__name__ else type(exc).__name__)
    detail = str(getattr(exc, 'message', None) or exc)
    lowered = (str(getattr(exc, 'code', '') or '') + ' ' + detail).casefold()
    input_limit = any(marker in lowered for marker in (
        'context_length_exceeded', 'maximum context length', 'context window exceeded',
        'prompt is too long', 'input token count exceeds', 'input tokens exceed',
        '上下文长度超过', '超过最大上下文', '输入 token 超过'))
    if input_limit:
        kind = '模型输入上下文上限'
    elif _is_tool_schema_rejection(status, lowered):
        kind = '接口不接受本轮工具的参数定义'
    if log_error:
        detail = re.sub(r'(sk-|Bearer\s+)[A-Za-z0-9._-]+', r'\1***', detail)[:2000]
        run_id = str(getattr(chat, 'autonomy_run_id', '') or '') if autonomy else ''
        source = ('glance' if run_id.startswith('glance:') else
                  'autonomy' if run_id else 'chat')
        try:
            chat.store.append(f'{chat.cfg.id}/provider-errors.jsonl', {
                'time': now(), 'model': provider.get('model'),
                'base_url': provider.get('base_url'), 'status': status,
                'input_context_limit': input_limit,
                'type': type(exc).__name__, 'detail': detail,
                'request_id': str(request_id or ''), 'kind': source, 'run_id': run_id})
            if input_limit:
                chat.store.append(f'{chat.cfg.id}/memory/_agent/diagnostics.jsonl', {
                    'time': now(), 'code': 'provider_input_context_limit',
                    'model': provider.get('model'), 'status': status})
        except (OSError, UserError):
            pass
    return RequestFailed(f'请求失败，未自动重试；输入已保存，本次保留预留费用。（{kind}，'
                         f'模型 {provider.get("model")}；详情在 data/{chat.cfg.id}/provider-errors.jsonl）')

def capabilities_of(provider):
    """Return explicit capability flags; unknown stays 'unknown' and is never treated as supported."""
    if not isinstance(provider, dict):
        return {'tools': 'unknown', 'image': 'unknown', 'thinking': 'unknown',
                'max_input_tokens': 0, 'max_output_tokens': None}
    raw_tools = provider.get('supports_tools')
    tools = raw_tools if type(raw_tools) is bool else 'unknown'
    modalities = provider.get('input_modalities')
    if isinstance(modalities, list) and modalities:
        image = 'image' in modalities
    else:
        image = 'unknown'
    return {
        'tools': tools,
        'image': image,
        'thinking': provider.get('thinking', 'enabled'),
        'max_input_tokens': int(provider.get('max_input_tokens') or 0),
        'max_output_tokens': provider.get('max_output_tokens'),
    }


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


class ModelRouter:
    """Durable cooldowns, candidate verification, bounded failover, and paused-task resume."""

    def __init__(self, store, character_id, *, clock=None, sleep=None):
        self.store = store
        self.character_id = character_id
        self.path = store.root / character_id / 'model-routing.json'
        self.lock = threading.RLock()
        self.clock = clock
        self._sleep = sleep or time.sleep
        self._claimed_task_id = None
        self.turn = threading.local()

    def _now(self):
        return _now_dt(self.clock)

    def _default_state(self):
        return {'version': 1, 'candidates': {}, 'paused_tasks': []}

    def _read(self):
        try:
            raw = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return self._default_state()
        except (OSError, ValueError, UnicodeError) as exc:
            raise UserError('模型切换记录无法读取；暂停派发，原记录未覆盖。') from exc
        if not isinstance(raw, dict):
            raise UserError('模型切换记录格式无效；暂停派发，原记录未覆盖。')
        candidates = raw.get('candidates') if isinstance(raw.get('candidates'), dict) else {}
        paused = raw.get('paused_tasks')
        if not isinstance(paused, list):
            old = raw.get('paused_task')
            paused = [old] if isinstance(old, dict) else []
        return {'version': 1, 'candidates': candidates, 'paused_tasks': paused}

    def _save(self, state):
        atomic_write_bytes(self.path, (json.dumps(state, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))

    def candidate_health(self, model_id):
        with self.store.mutex, self.lock:
            state = self._read()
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
        with self.store.mutex, self.lock:
            state = self._read()
            entry = dict(state['candidates'].get(model_id) or {})
            entry['consecutive_failures'] = 0
            entry['cooldown_until'] = None
            entry['cooldown_reason'] = ''
            entry['last_success_at'] = self._now().isoformat()
            latencies = list(entry.get('recent_latencies_ms') or [])
            latencies.append(max(0, round(float(latency_seconds) * 1000)))
            entry['recent_latencies_ms'] = latencies[-MAX_RECENT_LATENCIES:]
            state['candidates'][model_id] = entry
            self._save(state)

    def record_failure(self, model_id, kind, exc, *, set_cooldown=True, retry_after=None):
        if not model_id:
            return None
        with self.store.mutex, self.lock:
            state = self._read()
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
                elif kind == 'rate_limit':
                    base = RATE_LIMIT_COOLDOWN_BASE_SECONDS * (2 ** min(consecutive - 1, 5))
                    seconds = min(max(retry_after or 0, base), MAX_COOLDOWN_SECONDS)
                else:
                    base = TRANSIENT_COOLDOWN_BASE_SECONDS * (2 ** min(consecutive - 1, 5))
                    seconds = min(max(retry_after or 0, base), MAX_COOLDOWN_SECONDS)
                until_dt = now_dt + timedelta(seconds=seconds)
                cooldown_until = until_dt.isoformat()
                entry['cooldown_until'] = cooldown_until
                entry['cooldown_reason'] = kind
            state['candidates'][model_id] = entry
            self._save(state)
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

    def _candidate_cfg(self, chat, candidate, *, tools=None):
        if candidate.get('is_default'):
            out_tokens = (chat.cfg.tools.get('max_output_tokens', chat.cfg.max_output_tokens)
                          if tools is not None and isinstance(chat.cfg.tools, dict)
                          else chat.cfg.max_output_tokens)
            return replace(chat.cfg, provider=dict(chat.cfg.provider), max_output_tokens=out_tokens)
        provider = dict(candidate['provider'])
        models = getattr(chat.cfg, 'models', None)
        limits = models.effective_output_limits() if models is not None else {
            'chat': chat.cfg.max_output_tokens,
            'tools': (chat.cfg.tools or {}).get('max_output_tokens', chat.cfg.max_output_tokens),
        }
        model_limit = provider.get('max_output_tokens')
        chat_out = model_limit or limits['chat']
        tools_out = min(limits['tools'], model_limit) if model_limit else limits['tools']
        out_tokens = tools_out if tools is not None else chat_out
        return replace(
            chat.cfg,
            provider=provider,
            provider_name=candidate['name'],
            max_output_tokens=out_tokens,
        )

    def verify_candidate(self, chat, candidate, *, role, messages, tools, has_images,
                         require_explicit_capabilities, check_key=True, precomputed_tokens=None,
                         observed_tool_request='', chosen_route=False, automatic=False):
        """Re-verify ledger, authorization, key, cooldown, capabilities, context fit, and budget."""
        # 1. Ledger integrity: never dispatch when ledger cannot be verified.
        chat.budget._require_verified()
        day_room, month_room = chat.budget.headroom()

        model_id = candidate['id']
        models = getattr(chat.cfg, 'models', None)
        # 2. Re-check live authorization (having a key != authorized; revoked immediately rejected).
        if models is not None and not models.is_authorized(model_id, role=role):
            return False, 'not_authorized', None
        # 3. API key check (when ModelSettings manages keys).
        if models is not None and check_key and not candidate.get('key_set', False):
            return False, 'missing_key', None
        # 4. Cooldown check (persisted across restarts; no paid probing).
        health = self.candidate_health(model_id)
        if health['in_cooldown']:
            return False, f"in_cooldown:{health['cooldown_until']}", None
        # 5. Capability compatibility (unknown != supported).
        cand_cfg = self._candidate_cfg(chat, candidate, tools=tools)
        caps = capabilities_of(cand_cfg.provider)
        if tools and not chosen_route:
            if caps['tools'] is False:
                return False, 'tools_unsupported', None
            if (require_explicit_capabilities and (not automatic or candidate['is_default'])
                    and caps['tools'] is not True
                    and not (observed_tool_request and getattr(self.turn, 'tools_observed_on', None) == (
                        observed_tool_request, model_id, cand_cfg.provider.get('base_url'),
                        cand_cfg.provider.get('model')))):
                return False, 'tools_capability_unknown', None
        if has_images:
            if caps['image'] is False:
                return False, 'image_unsupported', None
            if require_explicit_capabilities and caps['image'] is not True:
                return False, 'image_capability_unknown', None
        # 6. Necessary context fit.
        if messages is not None:
            if precomputed_tokens is not None and candidate.get('is_default'):
                est_tokens = precomputed_tokens
            else:
                calibration = conservative_token_ratio(chat.budget.input_token_ratio(cand_cfg))
                image_tokens = image_tokens_for_provider(cand_cfg.provider)
                est_tokens = estimate_request_tokens(
                    messages, tools=tools, calibration=calibration, image_tokens=image_tokens)
            if est_tokens > int(cand_cfg.provider['max_input_tokens']):
                return False, 'context_too_long', None
        # 7. Budget check (shared daily/monthly + active category).
        if not (candidate.get('is_default') and precomputed_tokens is not None):
            needed = chat.budget.estimate_reserve_amount(cand_cfg, messages=messages, tools=tools)
            if needed > day_room or needed > month_room:
                return False, 'budget_insufficient', None
            category, character = chat.budget._reserve_category(needed)
            if category in ('autonomy', 'glance'):
                try:
                    chat.budget._enforce_category_budget(category, character, needed)
                except BudgetExceeded:
                    return False, 'budget_insufficient', None
        return True, '', cand_cfg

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

    def inspect_state(self, chat, *, role='peter'):
        candidates = self._candidates_for_role(chat, role)
        spend_map = self._today_spend_by_model(chat.budget)
        default_item = next((c for c in candidates if c['is_default']), candidates[0] if candidates else None)
        override = getattr(self.turn, 'override', None)
        live_actual = getattr(chat, 'last_actual_model', None)
        if isinstance(override, dict):
            active = {k: v for k, v in override.items() if k != 'provider'}
        elif isinstance(live_actual, dict) and live_actual.get('id'):
            active = {**live_actual, 'temporary': bool(default_item and live_actual.get('id') != default_item['id']),
                      'reason': 'failover' if default_item and live_actual.get('id') != default_item['id'] else ''}
        elif default_item:
            active = {'id': default_item['id'], 'channel': default_item['name'],
                      'model': default_item['provider'].get('model', ''),
                      'label': default_item['provider'].get('label') or default_item['provider'].get('model', ''),
                      'temporary': False, 'reason': ''}
        else:
            active = {'id': '', 'channel': chat.cfg.provider_name,
                      'model': chat.cfg.provider.get('model', ''), 'label': '',
                      'temporary': False, 'reason': ''}
        rows = []
        for item in candidates:
            provider = item['provider']
            model_name = provider.get('model', '')
            rows.append({
                'id': item['id'],
                'channel': item['name'],
                'model': model_name,
                'label': provider.get('label') or model_name,
                'is_default': item['is_default'],
                'authorized': True,
                'key_set': item['key_set'],
                'capabilities': capabilities_of(provider),
                'pricing': {**_pricing_summary(provider),
                            'today_spend_cny': format_cny(spend_map.get(model_name, Decimal(0)))},
                'health': self.candidate_health(item['id']),
            })
        budget_info = {}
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
            'configured': ({'id': default_item['id'], 'channel': default_item['name'],
                            'model': default_item['provider'].get('model', ''),
                            'label': default_item['provider'].get('label') or default_item['provider'].get('model', '')}
                           if default_item else None),
            'active': active,
            'candidates': rows,
            'budget': budget_info,
            'paused_task': self.paused_task(),
        }

    def _should_check_key(self, chat, *, for_select=False):
        models = getattr(chat.cfg, 'models', None)
        if models is None:
            return False
        if getattr(chat.model, '__qualname__', '').startswith('make_model.'):
            return True
        return bool(for_select and models.env_path.exists())

    def invoke_tool(self, chat, args, *, role='peter', messages=None, tools=None, has_images=False):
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
            ok, reason, _ = self.verify_candidate(
                chat, candidate, role=role, messages=messages, tools=tools,
                has_images=has_images, require_explicit_capabilities=True,
                check_key=self._should_check_key(chat, for_select=True),
            )
        except (BudgetExceeded, UserError) as exc:
            return f'Cannot switch model: {exc}', '被拒绝', 'model_routing'
        if not ok:
            return f'Model {model_id!r} cannot be selected right now ({reason}).', '被拒绝', 'model_routing'
        reason_text = str(args.get('reason') or '').strip()[:200]
        self.turn.override = {
            'id': candidate['id'],
            'channel': candidate['name'],
            'model': candidate['provider'].get('model', ''),
            'label': candidate['provider'].get('label') or candidate['provider'].get('model', ''),
            'provider': dict(candidate['provider']),
            'temporary': True,
            'reason': reason_text,
        }
        return (f"Temporarily switched to authorized candidate {candidate['id']} "
                f"({candidate['provider'].get('model')}, channel {candidate['name']}) for this turn. "
                'Long-term default is unchanged.'), '成功', 'model_routing'

    def _wait_with_cancel(self, chat, seconds, *, autonomy):
        if seconds <= 0:
            return True
        deadline = time.monotonic() + seconds
        while True:
            if not autonomy and chat.user_stop.is_set():
                return False
            if autonomy and chat.autonomy_should_yield and chat.autonomy_should_yield():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            self._sleep(min(0.1, remaining))

    def _ordered_candidates(self, chat, role, active_candidate_id=None):
        candidates = self._candidates_for_role(chat, role)
        by_id = {c['id']: c for c in candidates}
        ordered = []
        resuming = bool(getattr(self.turn, 'paused_task_id', None))
        override = getattr(self.turn, 'override', None)
        if isinstance(override, dict) and override.get('id'):
            # Include override id even if revoked so pre-dispatch verification explicitly catches & logs it.
            if override['id'] in by_id:
                ordered.append((by_id[override['id']], True))
            else:
                ordered.append(({
                    'id': override['id'], 'name': override.get('channel', ''),
                    'provider': dict(override.get('provider') or {}),
                    'is_default': False, 'authorized': False, 'key_set': False,
                }, True))
        if active_candidate_id and active_candidate_id in by_id:
            if not any(c['id'] == active_candidate_id for c, _ in ordered):
                item = by_id[active_candidate_id]
                ordered.append((item, bool(ordered) or resuming or not item['is_default']))
        for item in candidates:
            if not any(c['id'] == item['id'] for c, _ in ordered):
                # Legacy capability metadata is optional only for the user's original route.
                explicit = bool(ordered) or resuming or not item['is_default']
                ordered.append((item, explicit))
        return ordered

    def _same_reservation(self, chat, reservation_id, cand_cfg):
        if not reservation_id:
            return False
        from veil.core.budget import token_calibration_key
        rows = chat.budget.store.read_incremental('costs.jsonl')
        reserve = next((r for r in rows if r.get('type') == 'reserve' and r.get('id') == reservation_id), None)
        if reserve is None:
            return False
        if any(r.get('type') == 'settle' and r.get('id') == reservation_id for r in rows):
            return False
        expected_key = token_calibration_key(getattr(cand_cfg, 'provider_name', ''), cand_cfg.provider)
        return reserve.get('model') == cand_cfg.provider['model'] and reserve.get('provider_key') == expected_key

    def _call_with_candidate(self, chat, cand_cfg, model_messages, *, tools, detail, message_output):
        options = {'_candidate_provider': cand_cfg.provider, '_candidate_max_tokens': cand_cfg.max_output_tokens}
        if tools is not None or message_output or detail:
            options.update(tools=tools, message_output=message_output, detail=detail, max_tokens=cand_cfg.max_output_tokens)
        return chat._model_call(model_messages, **options)

    def _log_provider_error(self, chat, cand_cfg, cand_id, exc, request_id, autonomy):
        status = getattr(exc, 'status_code', None)
        detail = str(getattr(exc, 'message', None) or exc)
        lowered = (str(getattr(exc, 'code', '') or '') + ' ' + detail).casefold()
        input_limit = any(marker in lowered for marker in CONTEXT_LIMIT_MARKERS)
        run_id = str(getattr(chat, 'autonomy_run_id', '') or '') if autonomy else ''
        source = 'glance' if run_id.startswith('glance:') else 'autonomy' if run_id else 'chat'
        try:
            chat.store.append(f'{chat.cfg.id}/provider-errors.jsonl', {
                'time': now(), 'model': cand_cfg.provider.get('model'),
                'candidate_id': cand_id, 'channel': cand_cfg.provider_name,
                'base_url': cand_cfg.provider.get('base_url'), 'status': status,
                'input_context_limit': input_limit,
                'type': type(exc).__name__, 'detail': _redact(detail),
                'request_id': str(request_id or ''), 'kind': source, 'run_id': run_id,
            })
            if input_limit:
                chat.store.append(f'{chat.cfg.id}/memory/_agent/diagnostics.jsonl', {
                    'time': now(), 'code': 'provider_input_context_limit',
                    'model': cand_cfg.provider.get('model'), 'status': status,
                })
        except (OSError, UserError):
            pass

    def has_wider_candidate(self, chat, messages, tools, *, autonomy):
        role = 'glance' if chat.glance_mode else 'autonomy' if autonomy else 'peter'
        for candidate, explicit in self._ordered_candidates(chat, role):
            if (candidate['is_default'] or candidate['provider'].get('max_input_tokens', 0)
                    <= chat.cfg.provider['max_input_tokens']):
                continue
            ok, _, _ = self.verify_candidate(
                chat, candidate, role=role, messages=messages, tools=tools,
                has_images=messages_have_images(messages), require_explicit_capabilities=explicit,
                check_key=self._should_check_key(chat), automatic=True,
            )
            if ok:
                return True
        return False

    def reserve_for_turn(self, chat, tool_cfg, context, *, autonomy):
        """Reserve initial turn budget, falling back to an authorized candidate if default exceeds budget."""
        try:
            return chat.budget.reserve(tool_cfg, messages=context.messages, tools=context.tool_schema)[0]
        except BudgetExceeded:
            role = 'glance' if chat.glance_mode else 'autonomy' if autonomy else 'peter'
            has_images = bool(context.has_user_uploaded_photo or context.valid_transient)
            fallback = self.reserve_initial_candidate(
                chat, role=role, messages=context.messages, tools=context.tool_schema, has_images=has_images)
            if fallback is None:
                raise
            return fallback

    def reserve_initial_candidate(self, chat, *, role, messages, tools, has_images):
        """When the default model exceeds budget, try reserving the first compatible authorized candidate."""
        chat.budget._require_verified()
        has_real_models = self._should_check_key(chat)
        for candidate, require_explicit in self._ordered_candidates(chat, role):
            if candidate.get('is_default'):
                continue
            ok, _reason, cand_cfg = self.verify_candidate(
                chat, candidate, role=role, messages=messages, tools=tools,
                has_images=has_images, require_explicit_capabilities=require_explicit,
                check_key=has_real_models, automatic=True,
            )
            if not ok:
                continue
            try:
                req_id, _ = chat.budget.reserve(cand_cfg, messages=messages, tools=tools)
                return req_id
            except BudgetExceeded:
                continue
        return None

    def dispatch_step(self, chat, *, role, messages, tools, initial_reservation, has_images,
                      autonomy, request_id, active_candidate_id=None, detail=True,
                      message_output=True, prepare_messages=None, image_fallback=None,
                      precomputed_tokens=None, remaining_attempts=MAX_TOTAL_ATTEMPTS,
                      remaining_wait_seconds=MAX_TOTAL_WAIT_SECONDS, fresh_image=False):
        """Dispatch one model step with bounded retries, authorized failover, and independent billing."""
        # Hard check: if ledger is unverified/unreadable, never dispatch or failover.
        chat.budget._require_verified()
        chat.budget.totals()

        ordered = self._ordered_candidates(chat, role, active_candidate_id=active_candidate_id)
        has_real_models = self._should_check_key(chat)
        total_attempts = 0
        total_waited = 0.0
        unused_reservation = initial_reservation
        last_exc = None
        last_cand_cfg = None
        last_reservation = None
        failed_reasons = []
        image_rejected = False

        def release_unused():
            nonlocal unused_reservation
            if unused_reservation:
                try:
                    chat.budget.release_not_sent(unused_reservation)
                except UserError:
                    pass
                unused_reservation = None

        for candidate, require_explicit in ordered:
            if total_attempts >= remaining_attempts:
                break
            cand_id = candidate['id']
            chosen_route = (candidate is ordered[0][0] and candidate['is_default']
                            and not getattr(self.turn, 'paused_task_id', None))
            direct_image = chosen_route and fresh_image and has_images and role in ('peter', 'glance')
            ok, reason, cand_cfg = self.verify_candidate(
                chat, candidate, role=role, messages=messages, tools=tools,
                has_images=has_images and not direct_image, require_explicit_capabilities=require_explicit,
                check_key=has_real_models, precomputed_tokens=precomputed_tokens, chosen_route=chosen_route, automatic=True,
                # A successful tool call only proves support for the active route of this turn.
                observed_tool_request=(request_id if cand_id == active_candidate_id and candidate is ordered[0][0]
                                       and not getattr(self.turn, 'paused_task_id', None) else ''),
            )
            if not ok:
                failed_reasons.append({'id': cand_id, 'reason': reason})
                continue

            model_messages, sent_bytes = (
                prepare_messages(cand_cfg) if callable(prepare_messages) else (messages, 0)
            )
            candidate_attempts = 0
            while total_attempts < remaining_attempts and candidate_attempts <= MAX_CANDIDATE_RETRIES:
                paused_id = getattr(self.turn, 'paused_task_id', None)
                if ((not autonomy or paused_id) and chat.user_stop.is_set()
                        or (paused_id and self.is_paused_task_cancelled(paused_id))):
                    release_unused()
                    raise ModelStopped(f'已停止：{chat.cfg.name} 这一轮还没有发出消息。')
                if total_attempts > 0 and autonomy and chat.autonomy_should_yield and chat.autonomy_should_yield():
                    release_unused()
                    raise ModelStopped('Autonomous activity yielded before retry.')

                # Reserve independently for this specific attempt on cand_cfg.
                try:
                    if unused_reservation and self._same_reservation(chat, unused_reservation, cand_cfg):
                        attempt_res = chat.budget.ensure_reserve(
                            unused_reservation, cand_cfg, messages=model_messages, tools=tools)
                        unused_reservation = None
                    else:
                        release_unused()
                        attempt_res = chat.budget.reserve(
                            cand_cfg, messages=model_messages, tools=tools)[0]
                except BudgetExceeded as exc:
                    failed_reasons.append({'id': cand_id, 'reason': 'budget_insufficient'})
                    last_exc = exc
                    break

                chat.budget.mark_dispatched(attempt_res)
                total_attempts += 1
                candidate_attempts += 1
                started = time.monotonic()
                try:
                    response = self._call_with_candidate(
                        chat, cand_cfg, model_messages, tools=tools,
                        detail=detail, message_output=message_output,
                    )
                except (ModelStopped, KeyboardInterrupt, EOFError):
                    raise
                except RequestNotSent as exc:
                    chat.budget.release_not_sent(attempt_res)
                    if not has_real_models or len(ordered) == 1:
                        raise
                    failed_reasons.append({'id': cand_id, 'reason': 'not_sent'})
                    last_exc = exc
                    break
                except UserError:
                    # Local/ledger/missing-usage error: keep reservation occupied, do NOT retry or failover.
                    raise
                except Exception as exc:
                    if has_images and chat._is_image_input_rejection(exc):
                        kind, retryable, allow_failover, retry_after = 'image_unsupported', False, True, None
                        image_rejected = True
                    else:
                        kind, retryable, allow_failover, retry_after = classify_provider_error(exc)
                    self._log_provider_error(chat, cand_cfg, cand_id, exc, request_id, autonomy)
                    if direct_image and kind == 'image_unsupported':
                        release_unused()
                        if role == 'glance':
                            chat.last_transient_image_rejected = True
                        raise RequestFailed('当前模型接口不接收这张图。')
                    last_exc, last_cand_cfg, last_reservation = exc, cand_cfg, attempt_res
                    can_retry_same = (
                        retryable
                        and candidate_attempts <= MAX_CANDIDATE_RETRIES
                        and total_attempts < remaining_attempts
                    )
                    if can_retry_same:
                        delay = retry_after if retry_after is not None else DEFAULT_RETRY_BASE_SECONDS * candidate_attempts
                        remaining_wait = remaining_wait_seconds - total_waited
                        if delay <= remaining_wait and remaining_wait > 0:
                            # Charge the failed dispatched attempt conservatively before reserving a retry.
                            chat.budget.settle_upper_bound(attempt_res, accounting=f'failover-{kind}')
                            last_reservation = None
                            if not self._wait_with_cancel(chat, delay, autonomy=autonomy):
                                raise ModelStopped(f'已停止：{chat.cfg.name} 这一轮还没有发出消息。')
                            total_waited += delay
                            continue
                    # Done with this candidate: record failure & cooldown (no paid probing).
                    self.record_failure(
                        cand_id, kind, exc,
                        set_cooldown=kind in ('rate_limit', 'timeout', 'unavailable', 'auth'),
                        retry_after=retry_after,
                    )
                    failed_reasons.append({'id': cand_id, 'reason': kind})
                    if not allow_failover:
                        break
                    # Before trying another candidate, settle this dispatched failed attempt at upper bound
                    # so its unknown cost stays charged and the next candidate gets an independent reservation.
                    has_more = total_attempts < remaining_attempts and candidate is not ordered[-1][0]
                    if has_more:
                        chat.budget.settle_upper_bound(attempt_res, accounting=f'failover-{kind}')
                        last_reservation = None
                    break
                else:
                    latency = round(time.monotonic() - started, 3)
                    if tools and getattr(response[0], 'tool_calls', None):
                        self.turn.tools_observed_on = (request_id, cand_id, cand_cfg.provider.get('base_url'),
                                                       cand_cfg.provider.get('model'))
                    self.record_success(cand_id, latency)
                    chat.last_actual_model = {
                        'id': cand_id, 'channel': cand_cfg.provider_name,
                        'model': cand_cfg.provider.get('model', ''),
                        'label': cand_cfg.provider.get('label') or cand_cfg.provider.get('model', ''),
                    }
                    return response, cand_cfg, cand_id, attempt_res, sent_bytes, latency

        release_unused()
        # A provider rejecting images does not give us permission to drop the user's photo.
        # The caller may replace only optional old/transient images, after image-capable alternatives.
        if (total_attempts < remaining_attempts and has_images and callable(image_fallback)
                and (image_rejected or any(item['reason'] == 'image_unsupported' for item in failed_reasons))
                and image_fallback()):
            if last_reservation:
                chat.budget.settle_upper_bound(last_reservation, accounting='image-input-rejected')
            return self.dispatch_step(
                chat, role=role, messages=messages, tools=tools, initial_reservation=None,
                has_images=messages_have_images(messages), autonomy=autonomy, request_id=request_id,
                active_candidate_id=active_candidate_id, detail=detail, message_output=message_output,
                prepare_messages=prepare_messages, remaining_attempts=remaining_attempts-total_attempts,
                remaining_wait_seconds=remaining_wait_seconds-total_waited,
            )
        # All candidates failed or were unavailable.
        if last_exc is not None and isinstance(last_exc, BudgetExceeded) and all(
                item['reason'] == 'budget_insufficient' for item in failed_reasons):
            raise last_exc
        if last_exc is not None and last_cand_cfg is not None:
            # Already logged with candidate_id and channel by _log_provider_error above.
            err = request_failed(chat, last_exc, request_id, autonomy=autonomy,
                                 provider=last_cand_cfg.provider, log_error=False)
        else:
            reasons_text = ', '.join(f"{r['id']}:{r['reason']}" for r in failed_reasons) or 'no_candidates'
            if failed_reasons and all(r['reason'] == 'missing_key' for r in failed_reasons):
                raise RequestNotSent('本机 .env 缺少所选接口的 API Key，请按 README 填写。')
            if failed_reasons and all(r['reason'] == 'budget_insufficient' for r in failed_reasons):
                raise BudgetExceeded(f'所有授权候选模型均超出当前预算上限，未发送。（{reasons_text}）')
            if failed_reasons and all(r['reason'] == 'context_too_long' for r in failed_reasons):
                raise TooLong(f'所有授权候选模型均无法容纳当前必要上下文，未发送。（{reasons_text}）')
            err = RequestFailed(f'当前没有可用的授权候选模型，已停止本次派发。（{reasons_text}）')
            if failed_reasons and not _can_auto_resume(failed_reasons):
                err.chat_message = '当前没有可用的模型。请在模型设置检查授权和工具支持。'
            else:
                err.chat_message = '当前模型暂时不可用，可以稍后再点「请求回复」。'
        err.failed_candidates = failed_reasons
        err.all_candidates_unavailable = not (
            failed_reasons and all(r.get('reason') == 'provider_error' for r in failed_reasons)
        )
        raise err

    # ---- Paused task persistence & scheduled resume --------------------

    def paused_task(self):
        with self.store.mutex, self.lock:
            return self._find_task(self._read())

    def _earliest_resume_after(self, chat, role):
        now_dt = self._now()
        earliest = None
        for item in self._candidates_for_role(chat, role):
            health = self.candidate_health(item['id'])
            until = _parse_iso(health.get('cooldown_until'))
            if until and until > now_dt:
                if earliest is None or until < earliest:
                    earliest = until
        return (earliest or (now_dt + timedelta(seconds=RATE_LIMIT_COOLDOWN_BASE_SECONDS))).isoformat()

    def save_paused_task(self, chat, *, role, autonomy, request_id, goal, input_text,
                         completed_results, failure_reason, failed_candidates=(),
                         cost_cny='0', task_id=''):
        with self.store.mutex, self.lock:
            state = self._read()
            pending = state['paused_tasks']
            existing = next((task for task in pending if task['request_id'] == str(request_id or '')
                             and task['status'] in ('waiting', 'resuming')), None)
            same_task = existing is not None
            attempts = int(existing.get('resume_attempts', 0)) if same_task else 0
            max_attempts = int(existing.get('max_resume_attempts', DEFAULT_MAX_RESUME_ATTEMPTS)) if same_task else DEFAULT_MAX_RESUME_ATTEMPTS
            status = ('exhausted' if attempts >= max_attempts or not _can_auto_resume(failed_candidates)
                      else 'waiting')
            compact_results = [
                {'tool': str(r.get('tool') or '')[:60], 'path': str(r.get('path') or '')[:160],
                 'state': str(r.get('state') or '')[:20]}
                for r in (completed_results or ())[:16] if isinstance(r, dict)
            ]
            if same_task:
                for item in compact_results:
                    if item not in existing['completed_results']:
                        existing['completed_results'].append(item)
                compact_results = existing['completed_results']
                cost_cny = format_cny(Decimal(existing['cost_cny']) + Decimal(cost_cny))
            now_iso = self._now().isoformat()
            record = {
                'id': existing['id'] if same_task else uuid.uuid4().hex,
                'created_at': existing['created_at'] if same_task else now_iso,
                'updated_at': now_iso,
                'role': role,
                'autonomy': bool(autonomy),
                'request_id': str(request_id or ''),
                'task_id': str(task_id or ''),
                'goal': str(goal or '')[:500],
                'input_text': str(input_text or '')[:1000],
                'completed_results': compact_results,
                'cost_cny': str(cost_cny),
                'failure_reason': _redact(failure_reason),
                'failed_candidates': list(failed_candidates or ())[:10],
                'resume_after': self._earliest_resume_after(chat, role),
                'status': status,
                'resume_attempts': attempts,
                'max_resume_attempts': max_attempts,
            }
            if same_task:
                pending[pending.index(existing)] = record
            else:
                pending[:] = [task for task in pending if task['status'] in ('waiting', 'resuming')]
                pending.append(record)
            self._save(state)
            return record

    @staticmethod
    def _find_task(state, task_id=None):
        tasks = state['paused_tasks']
        if task_id:
            return next((task for task in tasks if task['id'] == task_id), None)
        return next((task for task in tasks if task['status'] == 'resuming'),
                    next((task for task in tasks if task['status'] == 'waiting'), tasks[-1] if tasks else None))

    def cancel_paused_task(self, reason='user_cancelled', task_id=None):
        with self.store.mutex, self.lock:
            state = self._read()
            targets = state['paused_tasks'] if reason == 'new_conversation' else [self._find_task(state, task_id)]
            changed = False
            for task in targets:
                if task and task['status'] in ('waiting', 'resuming'):
                    task.update(status='cancelled', cancel_reason=str(reason or 'user_cancelled')[:100],
                                updated_at=self._now().isoformat())
                    changed = True
            if changed:
                self._save(state)
            return changed

    def is_paused_task_cancelled(self, task_id=None):
        with self.store.mutex, self.lock:
            task = self._find_task(self._read(), task_id)
            return not task or task['status'] in ('cancelled', 'completed', 'exhausted')

    def _finish_claim(self, task_id, completed, failure=None):
        with self.store.mutex, self.lock:
            state = self._read()
            task = self._find_task(state, task_id)
            if task_id == self._claimed_task_id:
                self._claimed_task_id = None
            if not task or task['status'] != 'resuming':
                return False
            failures = getattr(failure, 'failed_candidates', ()) if failure is not None else ()
            retry = failure is None or bool(failures and _can_auto_resume(failures))
            task['status'] = ('completed' if completed else 'exhausted'
                              if not retry or task['resume_attempts'] >= task['max_resume_attempts'] else 'waiting')
            task['updated_at'] = self._now().isoformat()
            if failure is not None:
                task['failure_reason'] = _redact(str(failure))
                task['failed_candidates'] = list(failures)[:10]
            if not completed and task['status'] == 'waiting':
                task['resume_after'] = (self._now() + timedelta(seconds=RATE_LIMIT_COOLDOWN_BASE_SECONDS)).isoformat()
            self._save(state)
            return True

    def release_resuming_paused_task(self, task_id=None, *, failure=None):
        return self._finish_claim(task_id, False, failure)

    def complete_paused_task(self, task_id=None):
        return self._finish_claim(task_id, True)

    def claim_due_paused_task(self, chat):
        """Claim a waiting paused task when cooldown expired and an authorized candidate is ready.

        Never probes any provider. Stops immediately if user cancelled, revoked authorization,
        exceeded max resume attempts, or ledger is unverified.
        """
        with self.store.mutex, self.lock:
            state = self._read()
            previous = next((item for item in state['paused_tasks'] if item['status'] == 'resuming'), None)
            if previous is not None:
                if previous['id'] == self._claimed_task_id:
                    return None
                previous['status'] = 'waiting'
                self._save(state)
            now_dt = self._now()
            task = next((item for item in state['paused_tasks']
                         if item['status'] == 'waiting'
                         and (not item.get('autonomy') or not callable(getattr(chat, 'activity_enabled', None))
                              or chat.activity_enabled())
                         and (_parse_iso(item.get('resume_after')) or now_dt) <= now_dt), None)
            if task is None:
                return None
            if chat.user_stop.is_set():
                task['status'] = 'cancelled'
                task['cancel_reason'] = 'user_stop'
                task['updated_at'] = self._now().isoformat()
                self._save(state)
                return None
            if (task.get('role') == 'glance' or not _can_auto_resume(task.get('failed_candidates'))
                    or int(task.get('resume_attempts') or 0) >= int(task.get('max_resume_attempts') or DEFAULT_MAX_RESUME_ATTEMPTS)):
                task['status'] = 'exhausted'
                task['updated_at'] = now_dt.isoformat()
                self._save(state)
                return None
            if ledger_recovery.is_unverified(chat.store.root):
                return None
            role = task.get('role') or ('autonomy' if task.get('autonomy') else 'peter')
            candidates = self._candidates_for_role(chat, role)
            has_real_models = self._should_check_key(chat)
            eligible_any = [c for c in candidates if (not has_real_models or c.get('key_set'))]
            if not eligible_any:
                task['status'] = 'cancelled'
                task['cancel_reason'] = 'authorization_or_key_revoked'
                task['updated_at'] = now_dt.isoformat()
                self._save(state)
                return None
            ready = [c for c in eligible_any if not self.candidate_health(c['id'])['in_cooldown']]
            if not ready:
                task['resume_after'] = self._earliest_resume_after(chat, role)
                task['updated_at'] = now_dt.isoformat()
                self._save(state)
                return None
            task['resume_attempts'] = int(task.get('resume_attempts') or 0) + 1
            task['status'] = 'resuming'
            task['updated_at'] = now_dt.isoformat()
            self._save(state)
            self._claimed_task_id = task['id']
            return dict(task)

    def resume_context(self, task):
        completed = task.get('completed_results') or []
        done_text = '; '.join(
            f"{item['tool']} {item['path']} ({item['state']})" for item in completed if isinstance(item, dict)
        ) or 'none'
        return json.dumps({
            'resume_request_id': task.get('request_id') or '',
            'goal': task.get('goal') or task.get('input_text') or '',
            'spent_cny': task.get('cost_cny') or '0',
            'prior_tools': done_text,
            'previous_failure': task.get('failure_reason') or '',
        }, ensure_ascii=False, separators=(',', ':'))
