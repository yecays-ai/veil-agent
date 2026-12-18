"""Build and close clients, then translate one model request and response."""
import threading
from pathlib import Path

from veil.core.agent_types import RequestNotSent
from veil.core.facts import is_openai_official, parse_cache_usage
from veil.core.model_settings import output_capacity, read_request_key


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


def make_model(root, cfg, provider=None, timeout=MODEL_TIMEOUT_SECONDS, purpose=None):
    """Return (clients, call). Without `provider` every call uses cfg.provider as it is at that moment,
    so a model Lan switches to on the settings page answers from the next request (ticket 134)."""
    from httpx import ConnectError, ConnectTimeout
    from openai import APIConnectionError, OpenAI
    clients = {}
    lock = threading.Lock()

    def current():
        return provider if provider is not None else cfg.provider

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
        p = dict(_provider if _provider is not None else current())
        if p.get('missing'):
            raise RequestNotSent('请先在模型设置里选择一个可用的 API 模型。')
        client = client_for(p)
        if request_timeout is not None:
            client = client.with_options(timeout=max(0.001, min(timeout, request_timeout)))
        role = _purpose or purpose or ('background' if provider is not None else 'peter')
        models = getattr(cfg, 'models', None)
        options = p.get('_request_options')
        if options is None:
            options = models.data['request_options'].get(role, {}) if models is not None else {}
        extra = {}
        for field in ('temperature', 'top_p', 'reasoning_effort'):
            if field in options:
                extra[field] = options[field]
        if options.get('extra_body'):
            extra['extra_body'] = dict(options['extra_body'])
        if options.get('extra_headers'):
            extra['extra_headers'] = dict(options['extra_headers'])
        official_openai = is_openai_official(p)
        if official_openai and 'extra_body' in extra:
            extra['extra_body'].pop('thinking', None)
            if not extra['extra_body']:
                extra.pop('extra_body')
        if (thinking or p.get('thinking')) == 'disabled':
            extra.pop('reasoning_effort', None)
            if not official_openai and (p.get('thinking') or 'thinking' in extra.get('extra_body', {})):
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
