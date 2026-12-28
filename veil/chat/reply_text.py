"""Parse assistant text and keep private notes off the public timeline."""
import re

from veil.brain.recent_experiences import record_experience
from veil.chat import interactions
from veil.chat.turn import turn_output
from veil.core.agent_types import ChatOutput, RequestFailed, UserError, now

_HEART_RE = re.compile(
    r'<heart\b(?:(?P<clear>\s*/>(?:[^<]*?</heart\s*>)?)|(?:(?P<opening>\s*>)|[^>]*>)'
    r'(?P<body>.*?)(?:(?P<end></heart\s*>)|\Z)|[^>]*\Z)|</heart\s*>', re.I | re.S)


def split_bubbles(text, tools):
    """Split replies at authored line breaks, keeping fenced code and consecutive quotes together."""
    if not isinstance(text, str) or not (tools or {}).get('split_bubbles', True):
        return [text]
    bubbles, block, fence = [], [], None

    def flush():
        if block:
            bubbles.append('\n'.join(block))
            block.clear()

    for raw in text.splitlines():
        line = raw.rstrip()
        s = line.strip()
        if fence is not None:
            block.append(line)
            if s.startswith(fence):
                flush()
                fence = None
        elif s.startswith(('```', '~~~')):
            flush()
            fence, block = s[:3], [line]
        elif s.startswith('>'):
            block.append(s)
        else:
            flush()
            if s:
                bubbles.append(s)
    flush()
    return bubbles if len(bubbles) >= 2 else [text]


def unsent_bubbles(text, tools, sent):
    if not text.strip():
        return []
    parts = split_bubbles(text, tools)
    if not sent:
        return parts
    delivered = {body.strip() for body in sent if body.strip()}
    if text.strip() in delivered:
        return []
    # Compare only with earlier tool output, never collapse repetitions within this text.
    return [part for part in parts if part.strip() not in delivered]


def join_reply_continuation(previous, continuation):
    if not previous or not continuation:
        return previous + continuation
    for k in range(min(len(previous), len(continuation)), 0, -1):
        if previous.endswith(continuation[:k]):
            return previous + continuation[k:]
    return previous + continuation


def manage_thought(chat, arguments):
    if chat.turn.thought_sources is None:
        chat.turn.thought_sources = interactions.private_note_sources(chat)
    return chat.thoughts.invoke(arguments, sources=chat.turn.thought_sources)


def separate_heart(turn, text):
    if not isinstance(text, str) or ('<heart' not in text.lower() and '</heart' not in text.lower()):
        return text
    updates, nested_at = [], None

    def extract(m):
        nonlocal nested_at
        body = (m['body'] or '').strip()
        if '<heart' in body.lower():
            nested_at = m.start()
        updates.append('' if m['clear'] else (body if m['opening'] and m['end'] and body else None))
        return ''

    public = _HEART_RE.sub(extract, text).strip()
    if nested_at is not None:
        return _HEART_RE.sub('', text[:nested_at]).strip()
    if turn is not None and turn.heart_enabled and len(updates) == 1 and updates[0] is not None and updates[0] != turn.heart_note:
        if updates[0] and updates[0] == turn.projected_heart and turn.heart_note is None:
            turn.heart_repeated = True
            return public
        turn.heart_note, turn.heart_note_time = updates[0], now()
    return public


def delivery_heart(chat):
    fields = chat.turn.heart_fields()
    if fields and chat.turn.autonomy:
        note = {'time': fields['heart_note_time'], 'heart_note': fields['heart_note']}
        record_experience(chat.store, chat.cfg, {'kind': 'heart', 'id': 'heart', **note})
        chat.turn.delivered_heart = fields['heart_note']
        if not fields['heart_note']:
            return {}
    return fields


def commit_private_note(chat, request_id, message_ids):
    try:
        if not (fields := delivery_heart(chat)):
            return
        note = {'time': fields['heart_note_time'], 'heart_note': fields['heart_note']}
        if interactions.attach_private_note(chat, request_id, message_ids, note):
            chat.turn.delivered_heart = fields['heart_note']
    except (OSError, UserError) as exc:
        if chat.turn.autonomy or not chat.turn.delivered:
            raise RequestFailed('Private note could not be saved.') from exc
        turn_output(chat)(ChatOutput('这次心笺未能保存，聊天回复已保留。', is_error=True))
