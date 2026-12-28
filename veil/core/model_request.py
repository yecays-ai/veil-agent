"""Prepare provider-ready messages and fit requests to media, context, and budget limits."""
from dataclasses import replace
from decimal import Decimal

from veil.chat.attachment_utils import outbound_voice_receipts, project_media
from veil.core.agent_types import BudgetExceeded
from veil.core.facts import is_openai_official, thinking_enabled
from veil.core.model_settings import request_output_capacity


def _portable_history(messages):
    """Carry replies and tool results across routes without the previous provider's private fields."""
    history = []
    for message in messages:
        if message.get('role') == 'assistant':
            message = {k: v for k, v in message.items() if k in ('role', 'content', 'name', 'tool_calls')}
            if calls := message.get('tool_calls'):
                message['tool_calls'] = [{k: v for k, v in call.items() if k in ('id', 'type', 'function')} for call in calls]
        history.append(message)
    return history


def required_modalities(messages, *, include_historical_images=False):
    mods = set()
    for m in (messages or ()):
        if not isinstance(m, dict) or not isinstance(m.get('content'), list):
            continue
        for p in m['content']:
            if not isinstance(p, dict):
                continue
            kind = p.get('type')
            if kind == 'image_url' and (include_historical_images or not p.get('historical')):
                mods.add('image')
            elif kind == 'input_audio':
                mods.add('audio')
            elif kind == 'file':
                mods.add('pdf')
            elif kind in ('video', 'video_url', 'media'):
                mods.add('video')
            elif kind == 'media_reference' and not p.get('historical'):
                mime = str(p.get('mime') or '')
                if mime.startswith('audio/'):
                    mods.add('audio')
                elif mime == 'application/pdf':
                    mods.add('pdf')
                elif mime.startswith('video/'):
                    mods.add('video')
    return mods


def messages_have_images(messages):
    return 'image' in required_modalities(messages, include_historical_images=True)


def is_image_input_rejection(exc):
    status, detail = getattr(exc, 'status_code', None), str(getattr(exc, 'message', None) or exc).casefold()
    return any(t in detail for t in ('image', 'vision', 'multimodal', '图片', '图像', '视觉')) and (
        status in (400, 413, 415, 422) or any(
            t in detail for t in ('not support', 'unsupported', 'does not support', 'invalid type',
                                  'not allowed', 'unrecognized', 'unknown content', 'not implemented')))


def planning_output(cfg, role, *, tool_turn):
    return replace(cfg, max_output_tokens=1) if request_output_capacity(cfg, role, tool_turn)[0] else cfg


def remaining_wake_budget(chat):
    bg = chat.bg
    if bg and bg.run_id and bg.run_budget is not None:
        return bg.run_budget - chat.budget.wake_cost(chat.cfg.id, bg.run_id)


def fit_attempt_output(chat, turn, cfg, role, model_messages, tools, *, tool_turn, reserved, input_tokens, short_receipt=False):
    ceiling, window = request_output_capacity(cfg, role, tool_turn or tools is not None)
    thinking_wake = role == 'autonomy' and tool_turn and not is_openai_official(cfg.provider) and thinking_enabled(cfg.provider)
    base_ceiling = ceiling or cfg.max_output_tokens
    ceiling = min(base_ceiling, 512) if (short_receipt or (thinking_wake and tools is None)) else base_ceiling
    notices = getattr(chat, 'user_notices', None)
    wake_room = remaining_wake_budget(chat) if role == 'autonomy' and tools is not None else None
    has_bg = role == 'peter' and any(manager and manager.active_count() for manager in (
        getattr(notices, 'subagents', None), getattr(notices, 'host_jobs', None)))
    tokens, input_tokens = chat.budget.fit_request(
        cfg, ceiling, messages=model_messages, tools=tools, reserved=reserved or Decimal(0), remaining_cny=wake_room,
        context_window=window, estimated_input_tokens=input_tokens, output_budget_divisor=2 if has_bg else 1)
    if tokens < 1:
        raise BudgetExceeded('当前金额预算不足以支付本次输入及生成，未发送。')
    opts = cfg.provider.get('_request_options', {})
    has_effort = 'reasoning_effort' in opts or 'reasoning_effort' in opts.get('extra_body', {})
    if thinking_wake and not has_effort and (tokens <= 4096 or getattr(turn, 'autonomy_no_thinking', False)):
        turn.autonomy_no_thinking = True
        cfg = replace(cfg, provider={**cfg.provider, 'thinking': 'prefer_disabled'})
    return replace(cfg, max_output_tokens=tokens), input_tokens


def prepare_request(cfg, budget, role, history, tools, *, is_default, budget_preflight=False,
                    switched_tool_route=False, precomputed_tokens=None, media_dir=None, transcribe=None, hold=None):
    if switched_tool_route:
        history = _portable_history(history)
        precomputed_tokens = None
    proto = cfg.provider.get('protocol', 'openai')
    mod = cfg.provider.get('input_modalities')
    has_mod = isinstance(mod, list) and bool(mod)
    allow_image = (not has_mod) or ('image' in mod)
    allow_audio = (not has_mod) or ('audio' in mod)
    allow_pdf = (not has_mod) or ('pdf' in mod)
    allow_video = proto == 'gemini_native' and ((not has_mod) or ('video' in mod))
    needed = required_modalities(history)
    if 'video' in needed and not allow_video:
        return 'video_unsupported', None
    if has_mod and not is_default:
        for m in ('image', 'video', 'audio', 'pdf'):
            if m in needed and m not in mod:
                return f'{m}_unsupported', None
    media = dict(protocol=proto, images=allow_image, audio=allow_audio, files=allow_pdf, video=allow_video)
    projected = project_media(history, **media)
    if projected is None:
        return 'pdf_unsupported' if 'pdf' in needed else 'video_unsupported', None
    tokens = precomputed_tokens if projected is history else None
    history = projected
    if tokens is None and history is not None:
        tokens = budget.input_tokens(cfg, history, tools)
    if tokens is not None and tokens > cfg.provider['max_input_tokens']:
        return 'context_too_long', None
    outbound = history
    if media_dir is not None:
        outbound = project_media(history, **media, media_dir=media_dir, transcribe=transcribe)
        if outbound is None:
            return 'pdf_unsupported' if 'pdf' in needed else 'video_unsupported', None
    outbound, voice_listens = outbound_voice_receipts(outbound)
    if outbound != history:
        # Inline media loses its stored token/size metadata when projected for a provider.
        # Keep the larger estimate so a conversion can never make the request look cheaper.
        projected_tokens = budget.input_tokens(cfg, outbound, tools)
        tokens = projected_tokens if tokens is None else max(tokens, projected_tokens)
        if tokens > cfg.provider['max_input_tokens']:
            return 'context_too_long', None
    if budget_preflight:
        ceiling, window = request_output_capacity(cfg, role, tools is not None or role == 'autonomy')
        available, _ = budget.fit_request(
            cfg, ceiling or cfg.max_output_tokens, messages=outbound, tools=tools,
            context_window=window, estimated_input_tokens=tokens, reserved=budget.matching_hold(hold) or Decimal(0))
        if available < 1:
            return 'budget_insufficient', None
    return '', (cfg, history, outbound, tokens, voice_listens)
