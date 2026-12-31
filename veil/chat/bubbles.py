"""Validate and prepare bubble_up calls, including media and mixed card/text messages."""
import json
from contextlib import nullcontext

from veil.chat import processing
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
    row = processing.find_chat_row(chat, ref)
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
    if 'care_refs' in args:
        refs = args['care_refs']
        if (not chat.turn.autonomy or args.keys() - {'care_refs', 'text', 'done'}
                or not isinstance(refs, list) or not refs or not all(isinstance(v, str) and v for v in refs)
                or len(set(refs)) != len(refs)):
            raise ValueError('Use the distinct care references covered by this text bubble.')
        allowed.add('care_refs')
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
        if not stickers.read_file(found['file']):
            raise ValueError('That sticker file is unavailable. Nothing was sent.')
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


def send_message(chat, arguments, request_id, tool_call_id=None, *, queued=None):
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

    if chat.wait_for_composer and not chat.wait_for_composer():
        return _STOPPED
    scope = chat.outbox.batch(request_id, tool_call_id, messages) if turn.autonomy else nullcontext((messages, None))
    with scope as (pieces, prior):
        if not pieces:
            return prior
        return _publish_batch(chat, pieces, request_id, capture, args.get('done'), queued)


def _publish_batch(chat, pieces, request_id, capture, done, queued):
    # Only the caption can own an attachment. Prepare it before queueing its sticker.
    staged = None
    tail = pieces[-1][0]
    if len(pieces) > 1 and ('file' in tail or 'capture_ref' in tail):
        staged, error = _prepare_message(chat, tail, request_id, capture)
        if staged is None:
            return error

    saved = False
    try:
        for index, (piece, key) in enumerate(pieces):
            if index and chat.wait_for_composer and not chat.wait_for_composer():
                return _STOPPED
            if index and 'reply_to' in piece and not _quote_target(chat, piece['reply_to']):
                return _MISSING_QUOTE
            last = index == len(pieces) - 1
            if last and staged is not None:
                event, fallback = staged, None
            else:
                event, fallback = _prepare_message(chat, piece, request_id, capture if 'capture_ref' in piece else None)
                if event is None:
                    return fallback
            if last:
                # The batch owns the media until the private note is safe and submission takes over.
                staged = event
                event.update(delivery_heart(chat))
                staged = None
            if chat.turn.autonomy:
                outcome = chat.outbox.submit(key, event, queued)
            else:
                if chat.user_stop.is_set():
                    discard_message(chat, event)
                    return _STOPPED
                save_message(chat, event, chat.output)
                outcome = None
            if outcome is None:
                outcome = _bubble_receipt(chat, event, done=last and done, fallback=fallback)
            if outcome[1] not in ('成功', '已暂缓'):
                return outcome
            saved = True
        return outcome
    finally:
        if staged is not None:
            discard_message(chat, staged)
        if len(pieces) > 1 and saved:
            commit_private_note(chat, request_id, ())


def _prepare_message(chat, args, request_id, capture):
    """Return the outgoing event and any refusal or voice fallback for the tool."""
    event = chat.turn.reply_event(args.get('text', ''), request_id)
    fallback = None
    if 'care_refs' in args:
        event['care_refs'] = args['care_refs']
    if card := args.get('virtual_card'):
        try:
            event.update(card_fields(chat, card, event['message_id']))
        except UserError as exc:
            return None, (str(exc), '被拒绝', 'bubble_up')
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
            fallback = (f'Voice generation failed: {exc} The message was sent as text instead.', '成功', 'bubble_up（语音失败，已发文字）')
        except BaseException:
            discard_message(chat, event)
            raise
    return event, fallback


def _bubble_receipt(chat, event, *, done, fallback):
    if event.get('delivery_rejected') == 'care_no_longer_due':
        return 'This reminder is no longer due. Nothing sent.', '被拒绝', 'bubble_up'
    done = done and (not chat.turn.autonomy or chat.bg.is_glance or event.get('delivery_rejected'))
    if done:
        chat.turn.ending = 'bubble'
    if event.get('delivery_rejected'):
        return 'Message recorded but rejected: the recipient has blocked you.', '被拒绝', 'bubble_up'
    if fallback:
        return fallback
    if card := event.get('virtual_card'):
        result = identity_text(f'Sent a virtual {card["type"]} to {{user_name}}.', chat.cfg)
        if card.get('wallet_linked'):
            result += ' Your pocket balance changes on receipt.'
    else:
        result = 'Sent as a voice message.' if event.get('media') else 'Sent.'
    if done:
        result += ' Your turn ends here.'
    return result, '成功', 'bubble_up'


_STOPPED = 'This turn was stopped; no message was sent.', '被拒绝', 'bubble_up'
