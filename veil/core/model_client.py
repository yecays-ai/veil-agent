"""Build and close clients, then translate one model request and response."""
from concurrent.futures import Future, wait
import threading
from pathlib import Path

from veil.core.agent_types import RequestNotSent, UserError
from veil.core.facts import is_deepseek_official, is_openai_official, parse_cache_usage
from veil.core.model_settings import output_capacity, read_request_key, request_options_for


MODEL_TIMEOUT_SECONDS = 180
# The recall path and the background memory work call the same provider every turn. Both providers
# keep an idle HTTPS connection open far longer than one chat turn, while httpx drops idle sockets
# after 5 s by default.
CONNECTION_KEEPALIVE_SECONDS = 90.0
CONNECTION_WARM_TIMEOUT_SECONDS = 10.0


def connection_pool(timeout, keepalive_seconds=CONNECTION_KEEPALIVE_SECONDS):
    """An HTTPS pool whose idle socket outlives one chat turn."""
    import httpx
    return httpx.Client(timeout=timeout,
                        limits=httpx.Limits(max_connections=8, max_keepalive_connections=8,
                                            keepalive_expiry=keepalive_seconds))


def call_model(model, messages, cfg, role, *, stopped=None, **options):
    """Use the reserved route, even if settings change after a stopped caller leaves."""
    raw = getattr(model, '__dict__', {}).get('raw')
    if raw is not None:
        provider = dict(cfg.provider)
        models = getattr(cfg, 'models', None)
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


def complete_reserved_request(budget, model, messages, cfg, role, reservation, *,
                              stopped=None, input_bytes=None, accounting=None, category=None,
                              previous_usage=(None, None), accept_unknown_usage=False,
                              unknown_accounting='request-usage-unknown', provider_failure=None,
                              **options):
    """Execute and settle one dispatched text-model request across foreground and background."""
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
        settled = budget.settle_response(
            reservation, cfg, response, input_bytes=input_bytes, accounting=accounting,
            category=category, previous_usage=previous_usage, accept_unknown_usage=accept_unknown_usage)
    except (KeyboardInterrupt, EOFError):
        budget.settle_upper_bound(reservation, accounting=unknown_accounting)
        raise
    return response, settled, None


def make_model(root, cfg, provider=None, timeout=MODEL_TIMEOUT_SECONDS, purpose=None):
    """Return (clients, call). Without `provider` every call uses cfg.provider as it is at that moment,
    so a model Lan switches to on the settings page answers from the next request (ticket 134)."""
    from httpx import ConnectError, ConnectTimeout
    from openai import APIConnectionError, OpenAI
    clients = {}
    lock = threading.Lock()

    def client_for(p):
        if p.get('missing'):
            raise RequestNotSent('请先在模型设置里选择一个可用的 API 模型。')
        key = read_request_key(Path(root), getattr(cfg, 'models', None), p)
        if not key:
            raise RequestNotSent('本机 .env 缺少所选接口的 API Key，请按 README 填写。')
        with lock:
            cache_key = (p['base_url'], key)
            if cache_key not in clients:
                clients[cache_key] = OpenAI(api_key=key, base_url=p['base_url'], max_retries=0,
                                              timeout=timeout, http_client=connection_pool(timeout))
            return clients[cache_key]

    def call(messages, **options):
        models = getattr(cfg, 'models', None)
        if models is None:
            return _call(messages, **options)
        with models.env_lock, models.lock:
            if models.blocked:
                raise RequestNotSent('模型设置保存未完成，请重启恢复。')
            return _call(messages, **options)

    def _call(messages, *, json_output=False, max_tokens=None, thinking=None, detail=False,
              tools=None, message_output=False, request_timeout=None, _provider=None, _purpose=None):
        # `_provider` is a snapshot taken before an abandonable request starts, so a model Lan switches
        # to after pressing stop is never read by the abandoned request.
        p = _provider if _provider is not None else provider if provider is not None else cfg.provider
        client = client_for(p)
        if request_timeout is not None:
            client = client.with_options(timeout=max(0.001, min(timeout, request_timeout)))
        role = _purpose or purpose or ('background' if provider is not None else 'peter')
        models = getattr(cfg, 'models', None)
        options = p.get('_request_options')
        if options is None:
            options = request_options_for(p, models.data, role) if models is not None else {}
        extra = {key: options[key] for key in ('temperature', 'top_p', 'reasoning_effort') if key in options}
        for key in ('extra_body', 'extra_headers'):
            if options.get(key):
                extra[key] = dict(options[key])
        official_openai = is_openai_official(p)
        thinking = thinking or p.get('thinking')
        if thinking == 'prefer_disabled':
            # A background JSON job prefers no thinking, but relays do not share a
            # disable dialect. Preserve explicit scalar effort and use the object's
            # toggle only on a route known or explicitly configured to accept it.
            body = extra.get('extra_body', {})
            scalar = 'reasoning_effort' in extra or 'reasoning_effort' in body
            toggle = body.get('thinking')
            native_toggle = isinstance(toggle, dict) and toggle.get('type') in ('enabled', 'disabled')
            thinking = ('disabled' if not scalar and (is_deepseek_official(p) or native_toggle)
                        else None)
        thinking_disabled = thinking == 'disabled'
        if 'extra_body' in extra:
            # The SDK overlays extra_body; a dedicated setting or explicit disable wins.
            if thinking_disabled or 'reasoning_effort' in extra:
                extra['extra_body'].pop('reasoning_effort', None)
            if official_openai:
                extra['extra_body'].pop('thinking', None)
            if not extra['extra_body']:
                extra.pop('extra_body')
        if thinking_disabled:
            extra.pop('reasoning_effort', None)
            if not official_openai and (is_deepseek_official(p) or p.get('thinking')
                                        or 'thinking' in extra.get('extra_body', {})):
                extra['extra_body'] = {**extra.get('extra_body', {}), 'thinking': {'type': 'disabled'}}
        if json_output:
            extra['response_format'] = {'type': 'json_object'}
        requested_tokens = max_tokens or cfg.max_output_tokens
        cap, _ = output_capacity(p, {'request_options': {role: options}}, role, tools is not None)
        requested_tokens = min(requested_tokens, cap) if cap else requested_tokens
        request = {'model': p['model'], 'messages': messages, 'stream': False, **extra}
        if 'max_completion_tokens' in request.get('extra_body', {}):
            request['extra_body']['max_completion_tokens'] = requested_tokens
        else:
            request['max_tokens'] = requested_tokens
        if tools is not None:
            request['tools'] = tools
        try:
            response = client.chat.completions.create(**request)
        except APIConnectionError as exc:
            if isinstance(exc.__cause__, (ConnectError, ConnectTimeout)):
                raise RequestNotSent('未能建立模型连接，本次未发送。') from exc
            raise
        usage = response.usage
        prompt = getattr(usage, 'prompt_tokens', None)
        completion = getattr(usage, 'completion_tokens', None)
        # Native Anthropic counters exclude read/write cache tokens from input_tokens.
        if prompt is None and type(getattr(usage, 'input_tokens', None)) is int:
            prompt = usage.input_tokens + (getattr(usage, 'cache_read_input_tokens', 0) or 0)
            prompt += getattr(usage, 'cache_creation_input_tokens', 0) or 0
            completion = getattr(usage, 'output_tokens', completion)
        cached = parse_cache_usage(usage, prompt, response)
        choice = response.choices[0]
        result = (choice.message if tools is not None or message_output else choice.message.content,
                  prompt, completion, cached)
        return result + (choice.finish_reason,) if detail else result

    call.raw, call.provider_client = _call, client_for  # lock-free; the recall warm-up opens the connection with it
    return ModelClients(clients, lock), call


class ModelClients:
    """Closes every OpenAI client made for the models used during this run."""

    def __init__(self, clients, lock):
        self.clients, self.lock = clients, lock

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        with self.lock:
            for client in self.clients.values():
                client.close()
            self.clients.clear()
        return False

    def close(self):
        self.__exit__(None, None, None)
