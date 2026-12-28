"""Validate and prepare bubble_up calls, including media and mixed card/text messages."""
import json
from contextlib import nullcontext

from veil.chat import interactions as chat_interactions
from veil.chat import stickers as sticker_module
from veil.chat.attachment_utils import prepare_attachment
from veil.chat.delivery import discard_message, save_message
from veil.chat.reply_text import (
    commit_private_note,
    delivery_heart,
    separate_heart,
    split_bubbles,
)
from veil.core.agent_types import (
    BudgetExceeded,
    UserError,
    external_chat_source,
    identity_text,
    is_shared_chat_message,
)
from veil.life.virtual_cards import VirtualCardError, build_card, card_fields


def _pop_card(args):
    kind = 'transfer' if 'transfer' in args else 'gift'
    return build_card(kind, args.pop(kind), 'assistant')


def bubble_effect(args, tools):
    body = args.copy()
    if 'text' in body:
        body['text'] = separate_heart(None, body['text'])
    body.pop('done', None)
    if body.get('voice') is False:
        del body['voice']
    if 'transfer' in body or 'gift' in body:
        try:
            card = _pop_card(body)
        except VirtualCardError:
            return args
        body[card['type']] = card
    if len(parts := _bubble_parts(body, tools)) > 1:
        body['text'] = parts
    return body


def _bubble_parts(args, tools):
    # Cards and stickers occupy their own bubble and leave the caption splittable.
    if not args.get('voice') and args.keys() <= {'text', 'done', 'voice', 'transfer', 'gift', 'sticker'}:
        return split_bubbles(args.get('text'), tools)
    return []


_MISSING_QUOTE = 'That user message is no longer available to quote; nothing was sent.', '被拒绝', 'bubble_up'


def _quote_target(chat, ref):
    row = chat_interactions.find_chat_row(chat, ref)
    if is_shared_chat_message(row) and row.get('role') == 'user':
        return row


def _validate_bubble(captures, args, allowed):
    if unknown := sorted(set(args) - allowed):
        raise ValueError(f'bubble_up requires non-empty text (or supported attachments); unknown field(s): {", ".join(unknown)}.')
    if 'file' in args and 'capture_ref' in args:
        raise ValueError('Use either file or capture_ref in one bubble_up call, not both.')
    for flag, msg in (('done', 'bubble_up done must be a boolean (true or false).'), ('voice', 'bubble_up voice must be a boolean.')):
        if flag in args and type(args[flag]) is not bool:
            raise ValueError(msg)
    capture_payload = None
    if 'capture_ref' in args:
        if not isinstance(ref := args['capture_ref'], str) or not ref.strip() or len(ref) > 80:
            raise ValueError('bubble_up capture_ref must be the token returned by a browsing tool.')
        if (capture_payload := captures.get(ref.strip())) is None:
            raise ValueError('This capture_ref is invalid, expired, or not from the current turn; nothing was sent.')
        if args.get('voice') is True:
            raise ValueError('A captured image cannot be sent as a voice message; nothing was sent.')
        if 'text' in args and not isinstance(args['text'], str):
            raise ValueError('bubble_up text must be a string.')
    elif not isinstance(args.get('text'), str) or not args['text'].strip():
        raise ValueError('bubble_up requires non-empty text (or sticker/capture_ref).')
    if 'file' in args and (not isinstance(args['file'], str) or not args['file'].strip() or len(args['file']) > 240):
        raise ValueError('bubble_up file must be one Lab-relative path.')
    return capture_payload


def _bubble_messages(chat, args):
    """Validate the whole call before sending the first bubble. Suffixes are durable replay keys."""
    allowed = {'text', 'done', 'reply_to'}
    if 'care_ref' in args:
        if (not chat.turn.autonomy or not isinstance(args['care_ref'], str) or not args['care_ref']
                or args.keys() - {'care_ref', 'text', 'done'}):
            raise ValueError('Use a single text bubble for a due sleep reminder.')
        allowed.add('care_ref')
    if chat.voice is not None:
        allowed.add('voice')
    if callable(chat.attachment_saver):
        allowed.add('capture_ref')
        if callable(chat.attachment_reader):
            allowed.add('file')
    stickers = chat.sticker_library
    prefix = None
    has_text = isinstance(args.get('text'), str) and args['text'].strip()
    if 'transfer' in args or 'gift' in args:
        if 'transfer' in args and 'gift' in args:
            raise ValueError('Send a transfer or a gift, not both in one call. Nothing was sent.')
        if args.get('voice') is True or 'file' in args or 'sticker' in args:
            raise ValueError('A virtual card cannot include voice, a file, or a sticker. Nothing was sent.')
        prefix = {'virtual_card': _pop_card(args)}
        if not has_text:
            if args.keys() - {'done'} or type(args.get('done', False)) is not bool:
                raise ValueError('A virtual card is its own message. Nothing was sent.')
            return [(prefix, '')], None
        allowed.discard('reply_to')
    elif 'sticker' in args and stickers is not None:
        if args.get('voice') is True:
            raise ValueError('A sticker cannot be sent as a voice message; nothing was sent.')
        ref = args.pop('sticker')
        pack, _, name = ref.partition('/') if isinstance(ref, str) else ('', '', '')
        if not name or not (found := stickers.find(pack, name)):
            hint = sticker_module.not_found_hint(stickers, pack, name or None)
            raise ValueError(
                f'No sticker "{str(ref)[:80]}"; nothing was sent. {hint} '
                'Use the stickers tool to list a pack, and copy "pack/name" exactly.'
            )
        marker = sticker_module.marker(found['pack'], found['name'])
        if has_text or 'capture_ref' in args or 'file' in args:
            prefix = {'text': marker}
        else:
            args['text'] = marker

    capture = _validate_bubble(chat.turn.captures, args, allowed)
    messages = [(prefix, '')] if prefix else []
    suffix = ':text' if prefix else ''
    parts = _bubble_parts(args, chat.cfg.tools)
    if len(parts) > 1:
        messages.extend(({'text': part}, f'{suffix}:{index}') for index, part in enumerate(parts))
    else:
        messages.append((args, suffix))
    return messages, capture


def send_message(chat, arguments, request_id, tool_call_id=None):
    try:
        args = arguments.copy() if isinstance(arguments, dict) else json.loads(arguments)
    except (ValueError, TypeError):
        args = None
    if not isinstance(args, dict):
        return 'bubble_up requires non-empty text inside a JSON object.', '被拒绝', 'bubble_up'
    turn = chat.turn
    if 'text' in args:
        args['text'] = separate_heart(turn, args['text'])
    if 'reply_to' in args:
        if not (quote := _quote_target(chat, args['reply_to'])):
            return _MISSING_QUOTE
        args['reply_to'] = quote['message_id']
    try:
        messages, capture = _bubble_messages(chat, args)
    except VirtualCardError as exc:
        return f'{exc.en} Nothing was sent.', '被拒绝', 'bubble_up'
    except ValueError as exc:
        return str(exc), '被拒绝', 'bubble_up'

    multiple = len(messages) > 1
    saved = False
    if chat.wait_for_composer and not chat.wait_for_composer():
        return _STOPPED
    with chat.outbox.lock if turn.autonomy else nullcontext():
        previous = chat.outbox.saved_calls(request_id) if turn.autonomy else None
        try:
            for index, (piece, suffix) in enumerate(messages):
                if index and chat.wait_for_composer and not chat.wait_for_composer():
                    return _STOPPED
                last = index == len(messages) - 1
                if multiple and 'reply_to' in piece and not _quote_target(chat, piece['reply_to']):
                    return _MISSING_QUOTE
                if last and args.get('done'):
                    piece['done'] = True
                call_id = f'{tool_call_id}{suffix}' if tool_call_id and suffix else tool_call_id
                outcome = _deliver_message(chat, piece, request_id, call_id, previous,
                                           capture if last else None, include_heart=last)
                saved |= outcome[1] in ('成功', '已暂缓')
                if outcome[1] not in ('成功', '已存在', '已暂缓'):
                    break
            return outcome
        finally:
            if multiple and saved:
                commit_private_note(chat, request_id, ())


def _prepare_message(chat, args, request_id, capture):
    """Return the outgoing event and any refusal or voice fallback for the tool."""
    event = chat.turn.reply_event(args.get('text', ''), request_id)
    if 'care_ref' in args:
        event['care_ref'] = args['care_ref']
    if card := args.get('virtual_card'):
        try:
            event.update(card_fields(chat, card, event['message_id']))
        except UserError as exc:
            return None, (str(exc), '被拒绝', 'bubble_up')
        return event, None

    if 'reply_to' in args:
        event['reply_to'] = args['reply_to']
    if args.get('voice') and not chat.turn.autonomy and external_chat_source(chat.reply_source):
        return None, (f'{chat.reply_source.upper()} voice is unavailable. Use text or an image.', '被拒绝', 'bubble_up')
    if 'file' in args or capture is not None:
        attachment, error = prepare_attachment(chat.attachment_reader, chat.attachment_saver, args.get('file'), capture)
        if error:
            return None, error
        event['attachments'] = [attachment]
        if capture is not None:
            event['capture_source'] = {'source': capture.source, 'summary': capture.summary}
    if args.get('voice'):
        from veil.chat.voice_output import VoiceError
        try:
            event['media'] = chat.voice.synthesize(event['content'])
        except (BudgetExceeded, VoiceError) as exc:
            event['content'] = f'语音生成失败：{exc}\n{event["content"]}'
            return event, (f'Voice generation failed: {exc} The message was sent as text instead.', '成功', 'bubble_up（语音失败，已发文字）')
        except BaseException:
            discard_message(chat, event)
            raise
    return event, None


def _bubble_receipt(turn, event, cfg, *, done, fallback):
    if event.get('delivery_rejected') == 'care_no_longer_due':
        return 'This reminder is no longer due. Nothing sent.', '被拒绝', 'bubble_up'
    if done:
        turn.message_turn_done = True
    if event.get('delivery_rejected'):
        return 'Message recorded but rejected: the recipient has blocked you.', '被拒绝', 'bubble_up'
    if fallback:
        return fallback
    if card := event.get('virtual_card'):
        result = identity_text(f'Sent a virtual {card["type"]} to {{user_name}}.', cfg)
        if card.get('wallet_linked'):
            result += ' Your pocket balance changes on receipt.'
    else:
        result = 'Sent as a voice message.' if event.get('media') else 'Sent.'
    if done:
        result += ' Your turn ends here.'
    return result, '成功', 'bubble_up'


_STOPPED = 'This turn was stopped; no message was sent.', '被拒绝', 'bubble_up'


def _deliver_message(chat, args, request_id, tool_call_id, previous, capture_payload, *, include_heart):
    turn = chat.turn
    if turn.autonomy:
        key = getattr(chat.bg, 'run_id', None), request_id, tool_call_id
        if status := chat.outbox.check(key, previous):
            return status

    event, fallback = _prepare_message(chat, args, request_id, capture_payload)
    if event is None:
        return fallback
    if include_heart:
        event.update(delivery_heart(chat))
    if turn.autonomy:
        if status := chat.outbox.save_or_hold(key, event):
            return status
    elif chat.user_stop.is_set():
        discard_message(chat, event)
        return _STOPPED
    else:
        save_message(chat, event, chat.output)
    done = args.get('done') and (event.get('delivery_rejected') or not turn.autonomy or chat.bg.is_glance)
    return _bubble_receipt(turn, event, chat.cfg, done=done, fallback=fallback)
