"""Unified model transport: OpenAI-compatible, Gemini native generateContent, and optional image generation."""
import base64
import re
import threading
from concurrent.futures import Future, wait
from pathlib import Path
from types import SimpleNamespace

from veil.core.agent_types import (
    CHAT_MODEL_SLOT,
    HISTORY_CLOCK_PREFIX,
    RequestNotSent,
    UserError,
)
from veil.core.facts import (
    CacheUsage,
    is_deepseek_official,
    is_openai_official,
    minimum_output_tokens,
    parse_cache_usage,
    response_tools,
    uses_official_responses,
)
from veil.core.model_settings import (
    PLAN_PROTOCOL,
    PLAN_URL,
    output_capacity,
    read_request_key,
    request_options_for,
)

MODEL_TIMEOUT_SECONDS = 180
CONNECTION_KEEPALIVE_SECONDS = 90.0

_DATA_URI_RE = re.compile(r'^data:([^;]+);base64,([A-Za-z0-9+/=\s]+)$', re.I)
_MD_DATA_IMG_RE = re.compile(r'!\[[^\]]*\]\((data:image/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=\s]+)\)', re.I)
_GEMINI_FINISH = {'STOP': 'stop', 'MAX_TOKENS': 'length', 'SAFETY': 'content_filter', 'RECITATION': 'content_filter'}
_AUDIO_MIME = {'wav': 'audio/wav', 'mp3': 'audio/mpeg', 'ogg': 'audio/ogg', 'm4a': 'audio/mp4', 'webm': 'audio/webm'}


class ProviderHTTPError(RuntimeError):
    """HTTP error raised by a native protocol endpoint, compatible with classify_provider_error."""
    def __init__(self, status_code, message, response=None):
        super().__init__(message)
        self.status_code, self.message, self.response = status_code, message, response


class SubscriptionLimit(ProviderHTTPError):
    code = 'subscription_sharing_usage_limit_exceeded'

    def __init__(self):
        super().__init__(429, 'ChatGPT 订阅用量已达上限，本次未产生按量费用。')


class _ModelMessage(SimpleNamespace):
    def model_dump(self, exclude_none=True):
        out = {'role': 'assistant'}
        if self.content is not None or not exclude_none:
            out['content'] = self.content
        if self.tool_calls:
            out['tool_calls'] = [
                {'id': tc.id, 'type': 'function',
                 'function': {'name': tc.function.name, 'arguments': tc.function.arguments},
                 **({'thought_signature': tc.thought_signature} if getattr(tc, 'thought_signature', None) else {})}
                for tc in self.tool_calls
            ]
        if self.tool_calls and (response := getattr(self, 'response', None)):
            # A private note stripped before execution must not reappear through native replay.
            visible_parts = zip(self.original_parts, self.response_parts, strict=True)
            items = list(self.response_declarations)
            for item in response.output:
                if item.type == 'reasoning' and not item.encrypted_content:
                    continue
                if item.type == 'message':
                    original, content = next(visible_parts)
                    if content != original:
                        if content:
                            visible = {'role': 'assistant', 'content': content}
                            if item.phase:
                                visible['phase'] = item.phase
                            items.append(visible)
                        continue
                items.append(item.model_dump(exclude_none=True))
            out['response_items'] = items
        if getattr(self, 'reasoning_content', None):
            out['reasoning_content'] = self.reasoning_content
        return out


def connection_pool(timeout, keepalive_seconds=CONNECTION_KEEPALIVE_SECONDS):
    import httpx
    return httpx.Client(timeout=timeout, limits=httpx.Limits(max_connections=8, max_keepalive_connections=8, keepalive_expiry=keepalive_seconds))


def gemini_endpoint_url(base_url, model, action='generateContent'):
    base = (base_url or '').rstrip('/')
    if base.endswith('/v1beta'):
        prefix = base
    elif base.endswith('/v1'):
        prefix = base[:-3] + '/v1beta'
    else:
        prefix = base + '/v1beta'
    return f'{prefix}/models/{model.removeprefix("models/")}:{action}'


def _clean_gemini_schema(schema):
    if isinstance(schema, list):
        return [_clean_gemini_schema(v) for v in schema]
    if not isinstance(schema, dict):
        return schema
    return {k: _clean_gemini_schema(v) for k, v in schema.items() if k not in ('additionalProperties', '$schema', 'default')}


def _to_gemini_parts(content):
    if isinstance(content, str):
        return [{'text': content}] if content else []
    if not isinstance(content, list):
        return []
    parts = []
    for p in content:
        if not isinstance(p, dict):
            continue
        kind = p.get('type')
        if kind == 'text' and p.get('text'):
            parts.append({'text': p['text']})
        elif kind == 'image_url':
            url = (p.get('image_url') or {}).get('url', '')
            if m := _DATA_URI_RE.fullmatch(url.strip()):
                parts.append({'inlineData': {'mimeType': m[1], 'data': m[2].strip()}})
            elif url:
                parts.append({'fileData': {'fileUri': url}})
        elif kind == 'input_audio':
            audio = p.get('input_audio') or {}
            if audio.get('data'):
                fmt = str(audio.get('format') or 'wav').lower()
                parts.append({'inlineData': {'mimeType': _AUDIO_MIME.get(fmt, f'audio/{fmt}'), 'data': audio['data']}})
        elif kind == 'file':
            data = (p.get('file') or {}).get('file_data', '')
            if m := _DATA_URI_RE.fullmatch(data.strip()):
                parts.append({'inlineData': {'mimeType': m[1], 'data': m[2].strip()}})
        elif kind in ('video', 'video_url', 'media'):
            raw = p.get(kind) if isinstance(p.get(kind), dict) else p
            if isinstance(inl := raw.get('inline_data') or raw.get('inlineData'), dict) and inl.get('data'):
                parts.append({'inlineData': {'mimeType': inl.get('mime_type') or inl.get('mimeType') or 'video/mp4', 'data': inl['data']}})
            elif isinstance(uri := raw.get('file_uri') or raw.get('fileUri') or raw.get('url'), str) and uri.strip():
                if m := _DATA_URI_RE.fullmatch(uri.strip()):
                    parts.append({'inlineData': {'mimeType': m[1], 'data': m[2].strip()}})
                else:
                    fd = {'fileUri': uri.strip()}
                    if mt := raw.get('mime_type') or raw.get('mimeType'):
                        fd['mimeType'] = mt
                    parts.append({'fileData': fd})
    return parts


def _gemini_contents(messages):
    import json
    sys_parts, contents, call_names = [], [], {}
    model_messages = 0
    for msg in messages:
        role = msg.get('role')
        if role == 'system':
            if text := (msg.get('content') if isinstance(msg.get('content'), str) else ''):
                if text.startswith(HISTORY_CLOCK_PREFIX):
                    text = text.replace(HISTORY_CLOCK_PREFIX, f'History clock (model message #{model_messages + 1}, chronological):', 1)
                sys_parts.append({'text': text})
            continue
        if role == 'assistant':
            parts = _to_gemini_parts(msg.get('content'))
            for tc in msg.get('tool_calls') or ():
                fn = tc.get('function') if isinstance(tc, dict) else getattr(tc, 'function', None)
                cid = tc.get('id') if isinstance(tc, dict) else getattr(tc, 'id', '')
                name = fn.get('name') if isinstance(fn, dict) else getattr(fn, 'name', '')
                raw_args = fn.get('arguments') if isinstance(fn, dict) else getattr(fn, 'arguments', '{}')
                if cid and name:
                    call_names[cid] = name
                try:
                    parsed = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except ValueError:
                    parsed = {}
                fc_part = {'functionCall': {'name': name, 'args': parsed if isinstance(parsed, dict) else {}}}
                sig = tc.get('thought_signature') if isinstance(tc, dict) else getattr(tc, 'thought_signature', None)
                if sig:
                    fc_part['thoughtSignature'] = sig
                parts.append(fc_part)
            if parts:
                contents.append({'role': 'model', 'parts': parts})
                model_messages += 1
            continue
        if role == 'tool':
            cid = msg.get('tool_call_id') or ''
            fn_name = msg.get('name') or call_names.get(cid) or 'tool'
            resp_part = {'functionResponse': {'name': fn_name, 'response': {'result': msg.get('content') or ''}}}
            if contents and contents[-1]['role'] == 'user' and all('functionResponse' in p for p in contents[-1]['parts']):
                contents[-1]['parts'].append(resp_part)
            else:
                contents.append({'role': 'user', 'parts': [resp_part]})
            continue
        parts = _to_gemini_parts(msg.get('content')) or [{'text': ''}]
        if contents and contents[-1]['role'] == 'user' and not any('functionResponse' in p for p in contents[-1]['parts']):
            contents[-1]['parts'].extend(parts)
        else:
            contents.append({'role': 'user', 'parts': parts})
    return sys_parts, contents


def _build_gemini_payload(messages, *, max_tokens, tools, options, thinking_disabled):
    sys_parts, contents = _gemini_contents(messages)
    gen = {'maxOutputTokens': max_tokens}
    if 'temperature' in options:
        gen['temperature'] = options['temperature']
    if 'top_p' in options:
        gen['topP'] = options['top_p']
    if thinking_disabled:
        gen['thinkingConfig'] = {'thinkingBudget': 0}
    elif isinstance(tc := (options.get('extra_body') or {}).get('thinkingConfig'), dict):
        gen['thinkingConfig'] = dict(tc)
    elif effort := options.get('reasoning_effort'):
        gen['thinkingConfig'] = {'thinkingLevel': effort.upper()}
    payload = {'contents': contents, 'generationConfig': gen}
    if sys_parts:
        payload['systemInstruction'] = {'parts': sys_parts}
    if tools:
        decls = []
        for t in tools:
            fn = t.get('function') if isinstance(t, dict) else None
            if not isinstance(fn, dict):
                continue
            d = {'name': fn['name'], 'description': fn.get('description', '')}
            if params := fn.get('parameters'):
                d['parameters'] = _clean_gemini_schema(params)
            decls.append(d)
        if decls:
            payload['tools'] = [{'functionDeclarations': decls}]
    return payload


def _parse_gemini_usage(meta):
    if not isinstance(meta, dict):
        return None, None, CacheUsage(None, 'unreported')
    prompt = meta.get('promptTokenCount') if type(meta.get('promptTokenCount')) is int else None
    cand = meta.get('candidatesTokenCount') if type(meta.get('candidatesTokenCount')) is int else None
    thoughts = meta.get('thoughtsTokenCount') if type(meta.get('thoughtsTokenCount')) is int else None
    completion = (cand or 0) + (thoughts or 0) if (cand is not None or thoughts is not None) else None
    cached = meta.get('cachedContentTokenCount')
    modalities = {
        str(d['modality']).upper(): d['tokenCount']
        for d in (meta.get('promptTokensDetails') or ())
        if isinstance(d, dict) and d.get('modality') and type(d.get('tokenCount')) is int
    } or None
    if cached is None:
        cache = CacheUsage(None, 'unreported', None, thoughts, None, modalities)
    elif type(cached) is int and cached >= 0 and (prompt is None or cached <= prompt):
        cache = CacheUsage(cached, 'reported', 'usageMetadata.cachedContentTokenCount', thoughts, None, modalities)
    else:
        cache = CacheUsage(None, 'invalid', 'usageMetadata.cachedContentTokenCount', thoughts, None, modalities)
    return prompt, completion, cache


def _parse_gemini_response(data, *, want_message, detail):
    import json
    cand = (data.get('candidates') or [{}])[0]
    parts = (cand.get('content') or {}).get('parts') or []
    texts, thoughts, tool_calls = [], [], []
    for idx, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        if part.get('thought') is True and isinstance(part.get('text'), str):
            thoughts.append(part['text'])
        elif isinstance(part.get('text'), str):
            texts.append(part['text'])
        elif isinstance(fc := part.get('functionCall'), dict) and fc.get('name'):
            tool_calls.append(SimpleNamespace(
                id=f'call_{idx}',
                type='function',
                function=SimpleNamespace(name=fc['name'], arguments=json.dumps(fc.get('args') or {}, ensure_ascii=False)),
                thought_signature=part.get('thoughtSignature'),
            ))
    content = ''.join(texts) or None
    msg = _ModelMessage(content=content, tool_calls=tool_calls or None, reasoning_content=''.join(thoughts) or None)
    prompt, completion, cache = _parse_gemini_usage(data.get('usageMetadata'))
    finish = _GEMINI_FINISH.get(cand.get('finishReason'), (cand.get('finishReason') or '').lower() or None)
    body = msg if want_message else (content or '')
    res = (body, prompt, completion, cache)
    return res + (finish,) if detail else res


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
            return future
    return future.result()


def invalid_payload(exc):
    return (getattr(exc, 'status_code', None) == 422
            and 'failed to deserialize the json body into the target type' in str(getattr(exc, 'message', None) or exc).casefold())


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
        budget.settle_failure(reservation, cfg, exc, unknown_accounting)
        raise
    if isinstance(response, Future):
        budget.settle_after_stop(response, reservation, cfg, provider_failure=provider_failure, input_bytes=input_bytes, accounting=accounting,
                                 category=category, previous_usage=previous_usage, unknown_accounting=unknown_accounting)
        return None, None, None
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


def _responses_content(content):
    if isinstance(content, str):
        return content
    parts = []
    for part in content or []:
        if part.get('type') == 'text':
            parts.append({'type': 'input_text', 'text': part['text']})
        elif part.get('type') == 'image_url':
            image = part['image_url']
            parts.append({'type': 'input_image', 'image_url': image['url'],
                          'detail': image.get('detail', 'auto')})
        elif part.get('type') == 'file':
            parts.append({'type': 'input_file', **part['file']})
        elif part.get('type') == 'input_audio':
            audio = part['input_audio']
            parts.append({'type': 'input_audio', 'audio_url': f"data:audio/{audio['format']};base64,{audio['data']}"})
        else:
            raise RequestNotSent('Responses 暂不支持此媒体类型。')
    return parts


def _responses_input(messages):
    items = []
    for msg in messages:
        if msg['role'] == 'assistant' and msg.get('response_items'):
            items.extend(msg['response_items'])
            continue
        role, content = msg['role'], _responses_content(msg.get('content'))
        if role == 'tool':
            items.append({'type': 'function_call_output', 'call_id': msg['tool_call_id'], 'output': content})
        elif content:
            items.append({'role': 'developer' if role == 'system' else role, 'content': content})
        if role == 'assistant':
            for tc in msg.get('tool_calls') or []:
                fn = tc['function']
                items.append({'type': 'function_call', 'call_id': tc['id'], 'name': fn['name'], 'arguments': fn['arguments']})
    return items


def _call_responses(client, model, messages, tools, options, *, want_message, detail, max_output_tokens=None, disabled=False):
    # Subscription requests declare tools in the input and do not accept an output cap.
    plan = max_output_tokens is None
    req = {'model': model, 'input': _responses_input(messages), 'store': False, 'stream': True}
    declarations, choice = response_tools(messages, tools)
    req['input'].extend(declarations)
    if choice:
        req['tool_choice'] = choice
    extra = dict(options.get('extra_body') or {})
    effort = extra.pop('reasoning_effort', None)
    effort = options.get('reasoning_effort') or effort
    if not disabled and effort:
        req['reasoning'] = {'effort': effort}
    if not plan:
        req['max_output_tokens'] = max_output_tokens
        for key in ('temperature', 'top_p', 'extra_headers'):
            if key in options:
                req[key] = options[key]
        for key in ('thinking', 'max_completion_tokens', 'max_output_tokens', 'input', 'store', 'previous_response_id', 'conversation'):
            extra.pop(key, None)
        if extra:
            req['extra_body'] = extra
    with client.responses.create(**req) as stream:
        for event in stream:
            if event.type == 'response.completed' or (
                    event.type == 'response.incomplete' and getattr(event.response.incomplete_details, 'reason', None) == 'max_output_tokens'):
                final = event.response
                break
            if event.type in ('response.failed', 'response.incomplete', 'error'):
                error = getattr(getattr(event, 'response', None), 'error', event)
                if plan and getattr(error, 'code', None) == SubscriptionLimit.code:
                    raise SubscriptionLimit()
                raise RuntimeError('Responses 请求未完成。')
        else:
            raise RuntimeError('Responses 请求没有收到完成事件。')
    calls = [SimpleNamespace(id=item.call_id, type='function',
                             function=SimpleNamespace(name=item.name, arguments=item.arguments))
             for item in final.output if item.type == 'function_call']
    # Separate private notes across all phases before selecting public final text.
    messages = [item for item in final.output if item.type == 'message']
    parts = [''.join(p.text for p in item.content if p.type == 'output_text') for item in messages]
    heart_updates = None
    if not calls:
        from veil.chat.reply_text import split_heart_parts
        parts, heart_updates = split_heart_parts(parts)
        if any(item.phase == 'final_answer' for item in messages):
            parts = [part for item, part in zip(messages, parts, strict=True) if item.phase == 'final_answer']
    content = ''.join(parts) or None
    usage = final.usage
    prompt = getattr(usage, 'input_tokens', None)
    completion = getattr(usage, 'output_tokens', None)
    body = (_ModelMessage(content=content, tool_calls=calls, response=final, response_declarations=declarations,
                          response_parts=parts, original_parts=parts, heart_updates=heart_updates) if want_message else (content or ''))
    result = (body, prompt, completion, parse_cache_usage(usage, prompt, final))
    finish = 'length' if event.type == 'response.incomplete' else 'tool_calls' if calls else 'stop'
    return result + (finish,) if detail else result


class ModelConnectionFailed(RequestNotSent):
    """The model endpoint could not be reached before sending the request."""


def connection_not_sent(exc):
    from httpx import ConnectError, ConnectTimeout
    from openai import APIConnectionError
    return isinstance(exc, APIConnectionError) and isinstance(exc.__cause__, (ConnectError, ConnectTimeout))


def _chat_completion_payload(provider, messages, tools, options, max_tokens, disabled):
    request = {'model': provider['model'], 'messages': messages, 'stream': False}
    for key in ('temperature', 'top_p', 'reasoning_effort'):
        if key in options:
            request[key] = options[key]
    body = dict(options.get('extra_body') or {})
    if disabled or 'reasoning_effort' in request:
        body.pop('reasoning_effort', None)
    if is_openai_official(provider):
        body.pop('thinking', None)
    elif disabled and (is_deepseek_official(provider) or provider.get('thinking') or 'thinking' in body):
        body['thinking'] = {'type': 'disabled'}
    if disabled:
        request.pop('reasoning_effort', None)
    if 'max_completion_tokens' in body:
        body['max_completion_tokens'] = max_tokens
    else:
        request['max_tokens'] = max_tokens
    if body:
        request['extra_body'] = body
    if options.get('extra_headers'):
        request['extra_headers'] = dict(options['extra_headers'])
    if tools is not None:
        request['tools'] = tools
    return request


def _chat_completion_result(response, *, want_message, detail):
    usage = response.usage
    prompt, completion = getattr(usage, 'prompt_tokens', None), getattr(usage, 'completion_tokens', None)
    if prompt is None and type(getattr(usage, 'input_tokens', None)) is int:
        prompt = usage.input_tokens + (getattr(usage, 'cache_read_input_tokens', 0) or 0) + (getattr(usage, 'cache_creation_input_tokens', 0) or 0)
        completion = getattr(usage, 'output_tokens', completion)
    choice = response.choices[0]
    body = choice.message if want_message else choice.message.content
    res = (body, prompt, completion, parse_cache_usage(usage, prompt, response))
    return res + (choice.finish_reason,) if detail else res


def make_model(root, cfg, timeout=MODEL_TIMEOUT_SECONDS):
    import httpx
    from httpx import Client, ConnectError, ConnectTimeout
    from openai import APIConnectionError, OpenAI, RateLimitError
    clients, http_pools, lock = {}, {}, threading.Lock()

    def _snapshot(p, role):
        models = getattr(cfg, 'models', None)
        plan = p.get('protocol') == PLAN_PROTOCOL
        if p.get('missing'):
            raise RequestNotSent('请先在模型设置里选择一个可用的 API 模型。')
        if models is None:
            key = None if plan else read_request_key(root, None, p)
            return p, key, p.get('_request_options') or {}
        with models.env_lock, models.lock:
            if models.blocked or (plan and p.get('_settings_revision') != models.revision):
                raise RequestNotSent('模型设置正在更新，本次未发送。')
            key = None if plan else read_request_key(root, models, p)
            opts = p.get('_request_options')
            return dict(p), key, dict(opts if opts is not None else request_options_for(p, models.data, role))

    def client_for(p, key=None):
        if p.get('missing'):
            raise RequestNotSent('请先在模型设置里选择一个可用的 API 模型。')
        if key is None:
            key = read_request_key(Path(root), getattr(cfg, 'models', None), p)
        if not key:
            raise RequestNotSent('本机 .env 缺少所选接口的 API Key，请按 README 填写。')
        with lock:
            if (ck := (p['base_url'], key)) not in clients:
                clients[ck] = OpenAI(api_key=key, base_url=p['base_url'], max_retries=0, timeout=timeout, http_client=connection_pool(timeout))
            return clients[ck]

    def _http_pool(base_url):
        with lock:
            if base_url not in http_pools:
                http_pools[base_url] = connection_pool(timeout)
            return http_pools[base_url]

    def _call_gemini(p, key, messages, *, max_tokens, tools, options, thinking_disabled, message_output, detail, request_timeout):
        url = gemini_endpoint_url(p['base_url'], p['model'])
        payload = _build_gemini_payload(messages, max_tokens=max_tokens,
                                        tools=tools, options=options, thinking_disabled=thinking_disabled)
        headers = {'Content-Type': 'application/json', 'x-goog-api-key': key, 'Authorization': f'Bearer {key}',
                   **(options.get('extra_headers') or {})}
        pool = _http_pool(p['base_url'])
        try:
            resp = pool.post(url, json=payload, headers=headers,
                             timeout=request_timeout)
        except (ConnectError, ConnectTimeout) as exc:
            raise ModelConnectionFailed('未能建立模型连接，本次未发送。') from exc
        if resp.status_code >= 400:
            raise ProviderHTTPError(resp.status_code, resp.text[:400], response=resp)
        return _parse_gemini_response(resp.json(), want_message=tools is not None or message_output, detail=detail)

    def _call(messages, *, max_tokens=None, thinking=None, detail=False,
              tools=None, message_output=False, request_timeout=None, _provider=None, _purpose=None):
        raw_p = _provider if _provider is not None else cfg.provider
        role = _purpose or CHAT_MODEL_SLOT
        p, key, options = _snapshot(raw_p, role)
        duration = httpx.Timeout(timeout, read=None) if role == 'dream' else min(timeout, request_timeout or timeout)
        if p.get('protocol') == PLAN_PROTOCOL:
            from veil.core.chatgpt_plan import PlanError, access_token

            if p['base_url'].rstrip('/') != PLAN_URL or role == 'image_gen':
                raise RequestNotSent('ChatGPT 订阅仅支持官方地址的文本模型请求。')
            try:
                with OpenAI(api_key=access_token(root), base_url=PLAN_URL, max_retries=0, timeout=duration,
                            http_client=Client(timeout=duration, follow_redirects=False)) as client:
                    return _call_responses(client, p['model'], messages, tools, options,
                                      want_message=tools is not None or message_output, detail=detail)
            except PlanError as exc:
                raise RequestNotSent(str(exc)) from exc
            except RateLimitError as exc:
                body = exc.body if isinstance(exc.body, dict) else {}
                error = body.get('error')
                if (exc.code == SubscriptionLimit.code or body.get('code') == SubscriptionLimit.code
                        or (isinstance(error, dict) and error.get('code') == SubscriptionLimit.code)):
                    raise SubscriptionLimit() from exc
                raise
            except APIConnectionError as exc:
                if connection_not_sent(exc):
                    raise ModelConnectionFailed('未能建立 ChatGPT 连接，本次未发送。') from exc
                raise
        if not key:
            raise RequestNotSent('本机 .env 缺少所选接口的 API Key，请按 README 填写。')
        thinking = thinking or p.get('thinking')
        if thinking == 'prefer_disabled':
            body = options.get('extra_body', {})
            scalar = 'reasoning_effort' in options or 'reasoning_effort' in body
            toggle = body.get('thinking')
            can_toggle = is_deepseek_official(p) or (isinstance(toggle, dict) and toggle.get('type') in ('enabled', 'disabled'))
            thinking = 'disabled' if not scalar and can_toggle else None
        disabled = thinking == 'disabled'
        req_tokens = max_tokens or cfg.max_output_tokens
        cap, _ = output_capacity(p, {'request_options': {role: options}}, role, tools is not None)
        req_tokens = min(req_tokens, cap) if cap else req_tokens
        if p.get('protocol') == 'gemini_native':
            return _call_gemini(p, key, messages, max_tokens=req_tokens, tools=tools,
                                options=options, thinking_disabled=disabled, message_output=message_output,
                                detail=detail, request_timeout=duration)
        client = client_for(p, key=key)
        if duration != timeout:
            client = client.with_options(timeout=duration)
        try:
            if uses_official_responses(p):
                if req_tokens < minimum_output_tokens(p):
                    raise RequestNotSent('Responses 至少需要 16 个输出 tokens，未发送。')
                return _call_responses(client, p['model'], messages, tools, options, max_output_tokens=req_tokens,
                                       disabled=disabled, want_message=tools is not None or message_output, detail=detail)
            request = _chat_completion_payload(p, messages, tools, options, req_tokens, disabled)
            response = client.chat.completions.create(**request)
        except APIConnectionError as exc:
            if connection_not_sent(exc):
                raise ModelConnectionFailed('未能建立模型连接，本次未发送。') from exc
            raise
        return _chat_completion_result(response, want_message=tools is not None or message_output, detail=detail)

    _call.raw, _call.provider_client = _call, client_for
    return ModelClients(clients, http_pools, lock), _call


def generate_image(root, cfg, budget, prompt, *, reference_image=None, aspect_ratio=None, stopped=None, http_client=None):
    """Generate one image using the optional image_gen model; reserves and settles via Budget."""
    from dataclasses import replace

    import httpx

    from veil.chat.attachment_utils import (
        decode_image_data_uri,
        inspect_attachment,
        sniff_image,
    )
    from veil.core.model_settings import SettingsError, request_config

    try:
        img_cfg = request_config(cfg, 'image_gen', 4096, ceiling=True, chat_limit=False)
    except SettingsError as exc:
        raise RequestNotSent(str(exc)) from None
    provider = img_cfg.provider
    key = read_request_key(Path(root), getattr(cfg, 'models', None), provider)
    if not key:
        raise RequestNotSent('生图模型缺少 API Key，请在模型设置中填写。')
    if stopped and stopped():
        raise RequestNotSent('已停止，未发送生图请求。')
    if provider.get('protocol') != 'gemini_native' and reference_image:
        raise RequestNotSent('当前 OpenAI 兼容生图协议不支持传入角色参考图，请改用 Gemini 原生协议或关闭 include_self_reference。')
    per_call = provider.get('cny_per_call')
    if not per_call and provider.get('protocol') != 'gemini_native':
        # /images/generations cannot enforce a chat output limit.
        cap = provider.get('provider_output_tokens')
        if not cap and provider['output_cny_per_million']:
            raise RequestNotSent('按 token 生图缺少供应商输出上限，无法核对预算。请获取模型上限或选择按次计费的生图模型。')
        img_cfg = replace(img_cfg, max_output_tokens=cap or 0)

    def decode_image(encoded):
        try:
            return base64.b64decode(encoded)
        except (TypeError, ValueError) as exc:
            raise UserError('生图接口返回的图片编码无效。') from exc

    def settle_image(prompt_tokens, output_tokens, cache):
        if per_call:
            budget.settle_estimate((res_id, None), 'image-gen')
        else:
            budget.settle_response(res_id, img_cfg, (None, prompt_tokens, output_tokens, cache),
                                   accounting='image-gen', category='image_gen', accept_unknown_usage=True)

    gemini = provider.get('protocol') == 'gemini_native'
    headers = {'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'}
    if gemini:
        url = gemini_endpoint_url(provider['base_url'], provider['model'])
        headers['x-goog-api-key'] = key
        parts = []
        if reference_image:
            ref_mime, ref_bytes = reference_image
            parts.append({'inlineData': {'mimeType': ref_mime, 'data': base64.b64encode(ref_bytes).decode('ascii')}})
        parts.append({'text': prompt})
        gen_cfg = {'responseModalities': ['IMAGE', 'TEXT']}
        if not per_call:
            gen_cfg['maxOutputTokens'] = img_cfg.max_output_tokens
        if aspect_ratio:
            gen_cfg['imageConfig'] = {'aspectRatio': aspect_ratio}
        body = {'contents': [{'role': 'user', 'parts': parts}], 'generationConfig': gen_cfg}
    else:
        url = f"{provider['base_url'].rstrip('/')}/images/generations"
        body = {'model': provider['model'], 'prompt': prompt, 'n': 1, 'response_format': 'b64_json'}
        sizes = {'1:1': '1024x1024', '3:4': '1024x1536', '4:3': '1536x1024', '9:16': '1024x1792', '16:9': '1792x1024'}
        if aspect_ratio in sizes:
            body['size'] = sizes[aspect_ratio]

    res_id, _ = budget.reserve(img_cfg, category='image_gen', accounting='image-gen')
    client, dispatched = http_client, False
    try:
        client = http_client or connection_pool(MODEL_TIMEOUT_SECONDS)
        if stopped and stopped():
            raise RequestNotSent('已停止，未发送生图请求。')
        budget.mark_dispatched(res_id)
        dispatched = True
        resp = client.post(url, json=body, headers=headers)
        if resp.status_code >= 400:
            raise ProviderHTTPError(resp.status_code, resp.text[:400], response=resp)
        data = resp.json()
        if gemini:
            settle_image(*_parse_gemini_usage(data.get('usageMetadata')))
            raw_bytes, suffix, note_parts = None, None, []
            for part in ((data.get('candidates') or [{}])[0].get('content') or {}).get('parts') or ():
                if not isinstance(part, dict):
                    continue
                if isinstance(inl := part.get('inlineData'), dict) and inl.get('data'):
                    raw_bytes = decode_image(inl['data'])
                    kind = sniff_image(raw_bytes)
                    suffix = f'.{kind}' if kind else '.png'
                elif isinstance(txt := part.get('text'), str):
                    if m := _MD_DATA_IMG_RE.search(txt):
                        if decoded := decode_image_data_uri(m[1]):
                            suffix, raw_bytes = decoded
                        txt = _MD_DATA_IMG_RE.sub('', txt).strip()
                    if txt:
                        note_parts.append(txt)
            if not raw_bytes or not suffix:
                raise UserError('生图接口未返回有效图片数据。')
            meta = inspect_attachment('generated' + suffix, raw_bytes)
            return raw_bytes, meta['suffix'], meta['mime'], '\n'.join(note_parts)
        usage = data.get('usage')
        if not isinstance(usage, dict):
            usage = {}
        settle_image(usage.get('input_tokens', usage.get('prompt_tokens')),
                     usage.get('output_tokens', usage.get('completion_tokens')), None)
        item = (data.get('data') or [{}])[0]
        b64 = item.get('b64_json')
        if not isinstance(b64, str) or not b64:
            raise UserError('生图接口未返回 base64 图片数据。')
        raw_bytes = decode_image(b64)
        kind = sniff_image(raw_bytes) or 'png'
        meta = inspect_attachment(f'generated.{kind}', raw_bytes)
        return raw_bytes, meta['suffix'], meta['mime'], str(item.get('revised_prompt') or '')
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        budget.release_not_sent(res_id)
        raise RequestNotSent('未能建立生图接口连接，本次未发送。') from exc
    except BaseException as exc:
        if dispatched:
            budget.settle_upper_bound(res_id, accounting='image-gen-failed' if isinstance(exc, ProviderHTTPError) else 'image-gen-interrupted')
        else:
            budget.release_not_sent(res_id)
        raise
    finally:
        if http_client is None and client is not None:
            client.close()


class ModelClients:
    def __init__(self, clients, http_pools, lock):
        self.clients, self.http_pools, self.lock = clients, http_pools, lock

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        with self.lock:
            for c in (*self.clients.values(), *self.http_pools.values()):
                c.close()
            self.clients.clear()
            self.http_pools.clear()
        return False

    def close(self):
        self.__exit__(None, None, None)
