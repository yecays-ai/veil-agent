"""Build and close OpenAI clients, then translate one model request and response."""
from concurrent.futures import Future, wait
from pathlib import Path
import threading

from veil.core.agent_types import RequestNotSent, UserError
from veil.core.facts import is_deepseek_official, is_openai_official, parse_cache_usage
from veil.core.model_settings import output_capacity, read_request_key, request_options_for

MODEL_TIMEOUT_SECONDS = 180
CONNECTION_KEEPALIVE_SECONDS = 90.0
CONNECTION_WARM_TIMEOUT_SECONDS = 10.0


def connection_pool(timeout, keepalive_seconds=CONNECTION_KEEPALIVE_SECONDS):
    import httpx
    return httpx.Client(timeout=timeout, limits=httpx.Limits(max_connections=8, max_keepalive_connections=8, keepalive_expiry=keepalive_seconds))


def call_model(model, messages, cfg, role, *, stopped=None, **options):
    raw = getattr(model, '__dict__', {}).get('raw')
    if raw is not None:
        provider, models = dict(cfg.provider), getattr(cfg, 'models', None)
        if models is not None and '_settings_revision' not in provider:
            with models.lock:
                if models.blocked:
                    raise RequestNotSent('模型设置保存未完成，请重启恢复。')
                provider['_settings_revision'] = models.revision
                provider.setdefault('_request_options', request_options_for(provider, models.data, role))
        options.update(_provider=provider, _purpose=role, max_tokens=cfg.max_output_tokens)
        model = raw
    if stopped is None:
        return model(messages, **options)
    future = Future()
    def run():
        try:
            if stopped():
                raise RequestNotSent('Stopped before the model request was sent.')
            future.set_result(model(messages, **options))
        except BaseException as exc:
            future.set_exception(exc)
    threading.Thread(target=run, name='veil-model-call', daemon=True).start()
    while not wait([future], timeout=0.25).done:
        if stopped():
            return None
    return future.result()


def complete_reserved_request(budget, model, messages, cfg, role, reservation, *, stopped=None, input_bytes=None,
                              accounting=None, category=None, previous_usage=(None, None), accept_unknown_usage=False,
                              unknown_accounting='request-usage-unknown', provider_failure=None, **options):
    try:
        response = call_model(model, messages, cfg, role, stopped=stopped, **options)
    except RequestNotSent:
        budget.release_not_sent(reservation)
        raise
    except BaseException as exc:
        if provider_failure is not None and isinstance(exc, Exception) and not isinstance(exc, (UserError, EOFError)):
            return None, None, provider_failure(exc)
        budget.settle_upper_bound(reservation, accounting=unknown_accounting)
        raise
    if response is None and (stopped is not None or provider_failure is not None):
        budget.settle_upper_bound(reservation, accounting=unknown_accounting)
        return None, None, None
    try:
        settled = budget.settle_response(reservation, cfg, response, input_bytes=input_bytes, accounting=accounting,
                                         category=category, previous_usage=previous_usage, accept_unknown_usage=accept_unknown_usage)
    except (KeyboardInterrupt, EOFError):
        budget.settle_upper_bound(reservation, accounting=unknown_accounting)
        raise
    return response, settled, None


def make_model(root, cfg, provider=None, timeout=MODEL_TIMEOUT_SECONDS, purpose=None):
    from httpx import ConnectError, ConnectTimeout
    from openai import APIConnectionError, OpenAI
    clients, lock = {}, threading.Lock()

    def client_for(p):
        if p.get('missing'):
            raise RequestNotSent('请先在模型设置里选择一个可用的 API 模型。')
        if not (key := read_request_key(Path(root), getattr(cfg, 'models', None), p)):
            raise RequestNotSent('本机 .env 缺少所选接口的 API Key，请按 README 填写。')
        with lock:
            if (ck := (p['base_url'], key)) not in clients:
                clients[ck] = OpenAI(api_key=key, base_url=p['base_url'], max_retries=0, timeout=timeout, http_client=connection_pool(timeout))
            return clients[ck]

    def call(messages, **options):
        if (models := getattr(cfg, 'models', None)) is None:
            return _call(messages, **options)
        with models.env_lock, models.lock:
            if models.blocked:
                raise RequestNotSent('模型设置保存未完成，请重启恢复。')
            return _call(messages, **options)

    def _call(messages, *, json_output=False, max_tokens=None, thinking=None, detail=False,
              tools=None, message_output=False, request_timeout=None, _provider=None, _purpose=None):
        p = _provider if _provider is not None else provider if provider is not None else cfg.provider
        client = client_for(p)
        if request_timeout is not None:
            client = client.with_options(timeout=max(0.001, min(timeout, request_timeout)))
        role = _purpose or purpose or ('background' if provider is not None else 'peter')
        models = getattr(cfg, 'models', None)
        options = (
            p.get('_request_options') if p.get('_request_options') is not None
            else (request_options_for(p, models.data, role) if models is not None else {})
        )
        extra = {k: options[k] for k in ('temperature', 'top_p', 'reasoning_effort') if k in options}
        for k in ('extra_body', 'extra_headers'):
            if options.get(k):
                extra[k] = dict(options[k])
        official_openai = is_openai_official(p)
        thinking = thinking or p.get('thinking')
        if thinking == 'prefer_disabled':
            body = extra.get('extra_body', {})
            scalar = 'reasoning_effort' in extra or 'reasoning_effort' in body
            toggle = body.get('thinking')
            can_toggle = is_deepseek_official(p) or (
                isinstance(toggle, dict) and toggle.get('type') in ('enabled', 'disabled')
            )
            thinking = 'disabled' if not scalar and can_toggle else None
        disabled = thinking == 'disabled'
        if 'extra_body' in extra:
            if disabled or 'reasoning_effort' in extra:
                extra['extra_body'].pop('reasoning_effort', None)
            if official_openai:
                extra['extra_body'].pop('thinking', None)
            if not extra['extra_body']:
                extra.pop('extra_body')
        if disabled:
            extra.pop('reasoning_effort', None)
            if not official_openai and (is_deepseek_official(p) or p.get('thinking') or 'thinking' in extra.get('extra_body', {})):
                extra['extra_body'] = {**extra.get('extra_body', {}), 'thinking': {'type': 'disabled'}}
        if json_output:
            extra['response_format'] = {'type': 'json_object'}
        req_tokens = max_tokens or cfg.max_output_tokens
        cap, _ = output_capacity(p, {'request_options': {role: options}}, role, tools is not None)
        req_tokens = min(req_tokens, cap) if cap else req_tokens
        request = {'model': p['model'], 'messages': messages, 'stream': False, **extra}
        if 'max_completion_tokens' in request.get('extra_body', {}):
            request['extra_body']['max_completion_tokens'] = req_tokens
        else:
            request['max_tokens'] = req_tokens
        if tools is not None:
            request['tools'] = tools
        try:
            response = client.chat.completions.create(**request)
        except APIConnectionError as exc:
            if isinstance(exc.__cause__, (ConnectError, ConnectTimeout)):
                raise RequestNotSent('未能建立模型连接，本次未发送。') from exc
            raise
        usage = response.usage
        prompt, completion = getattr(usage, 'prompt_tokens', None), getattr(usage, 'completion_tokens', None)
        if prompt is None and type(getattr(usage, 'input_tokens', None)) is int:
            prompt = usage.input_tokens + (getattr(usage, 'cache_read_input_tokens', 0) or 0) + (getattr(usage, 'cache_creation_input_tokens', 0) or 0)
            completion = getattr(usage, 'output_tokens', completion)
        choice = response.choices[0]
        body = choice.message if tools is not None or message_output else choice.message.content
        res = (body, prompt, completion, parse_cache_usage(usage, prompt, response))
        return res + (choice.finish_reason,) if detail else res

    call.raw, call.provider_client = _call, client_for
    return ModelClients(clients, lock), call


class ModelClients:
    def __init__(self, clients, lock):
        self.clients, self.lock = clients, lock

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        with self.lock:
            for c in self.clients.values():
                c.close()
            self.clients.clear()
        return False

    def close(self):
        self.__exit__(None, None, None)
