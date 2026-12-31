"""Parse assistant text and keep private notes off the public timeline."""
import re
from collections import Counter

from veil.brain.recent_experiences import record_heart
from veil.chat import message_actions
from veil.chat.turn import turn_output
from veil.core.agent_types import ChatOutput, RequestFailed, UserError, now

_HEART_RE = re.compile(
    r'<heart\b(?:(?P<clear>\s*/>(?:[^<]*?</heart\s*>)?)|(?:(?P<opening>\s*>)|[^>]*>)'
    r'(?P<body>.*?)(?:(?P<end></heart\s*>)|\Z)|[^>]*\Z)|</heart\s*>', re.I | re.S)


def _blocks(text):
    """Yield original line offsets and display text, keeping fences and consecutive quotes intact."""
    lines = text.splitlines(keepends=True)
    index = offset = 0
    while index < len(lines):
        start = offset
        raw = lines[index]
        index += 1
        offset += len(raw)
        line = raw.strip()
        if not line:
            continue
        if opening := re.match(r'`{3,}|~{3,}', line):
            fence = opening.group()
            code = [raw.rstrip()]
            while index < len(lines):
                raw = lines[index]
                index += 1
                offset += len(raw)
                code.append(raw.rstrip())
                close = raw.strip()
                if len(close) >= len(fence) and not close.strip(fence[0]):
                    break
            line = '\n'.join(code)
        elif line.startswith('>'):
            quote = [line]
            while index < len(lines) and lines[index].lstrip().startswith('>'):
                quote.append(lines[index].strip())
                offset += len(lines[index])
                index += 1
            line = '\n'.join(quote)
        yield start, line


def split_bubbles(text, tools, *, sent=()):
    if not isinstance(text, str) or not text.strip():
        return []
    split = (tools or {}).get('split_bubbles', True)
    if not split and not sent:
        return [text]

    # Match authored blocks independently of how the tool grouped or displayed them.
    # Each earlier occurrence can account for only one repeated block.
    delivered = Counter(block.strip() for body in sent for _, block in _blocks(body))
    blocks = list(_blocks(text))
    kept = []
    for index, (start, block) in enumerate(blocks):
        key = block.strip()
        if delivered[key]:
            delivered[key] -= 1
        elif split:
            kept.append(block)
        else:
            end = blocks[index + 1][0] if index + 1 < len(blocks) else len(text)
            kept.append(text[start:end])
    if len(kept) == len(blocks) and (not split or len(blocks) == 1):
        return [text]
    if split or not kept:
        return kept
    return [''.join(kept).rstrip()]


def manage_thought(chat, arguments):
    if chat.turn.thought_sources is None:
        chat.turn.thought_sources = message_actions.private_note_sources(chat)
    source = None if chat.turn.autonomy else chat.turn.request_id
    if source:
        chat.turn.thought_sources.add(source)
    result = chat.thoughts.invoke(arguments, sources=chat.turn.thought_sources, source=source)
    if source and result[1] == '成功' and arguments.get('action') == 'create':
        chat.turn.created_idea = True
    return result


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
            turn.recorded_heart = updates[0]
            return public
        turn.private_note = {'heart_note': updates[0], 'time': now()}
    return public


def replay_visible_parts(parts, visible):
    """Keep public text in its original output items after private notes are removed."""
    source = ''.join(parts)
    if source == visible:
        return parts
    kept, cursor = [], 0
    for match in _HEART_RE.finditer(source):
        kept.append((cursor, match.start()))
        if '<heart' in (match['body'] or '').lower():
            break
        cursor = match.end()
    else:
        kept.append((cursor, len(source)))
    pieces, offset = [], 0
    for part in parts:
        end = offset + len(part)
        pieces.append(''.join(source[max(start, offset):min(stop, end)]
                              for start, stop in kept if start < end and stop > offset))
        offset = end
    joined = ''.join(pieces)
    start = len(joined) - len(joined.lstrip())
    stop = start + len(joined.strip())
    offset = 0
    for index, part in enumerate(pieces):
        pieces[index] = part[max(0, start - offset):max(0, min(len(part), stop - offset))]
        offset += len(part)
    return pieces if ''.join(pieces) == visible else [''] * len(parts)


def delivery_heart(chat):
    fields = chat.turn.heart_fields()
    if fields and chat.turn.autonomy:
        record_heart(chat.store, chat.cfg, chat.turn.private_note)
        chat.turn.recorded_heart = fields['heart_note']
        if not fields['heart_note']:
            return {}
    return fields


def commit_private_note(chat, request_id, message_ids):
    try:
        fields = delivery_heart(chat)
        if fields or chat.turn.created_idea:
            note = dict(chat.turn.private_note or {})
            if chat.turn.created_idea:
                note['thought_source'] = request_id
            if message_actions.attach_private_note(chat, request_id, message_ids, note):
                chat.turn.created_idea = False
                chat.turn.recorded_heart = note.get('heart_note')
    except (OSError, UserError) as exc:
        if chat.turn.autonomy or not chat.turn.delivered:
            raise RequestFailed('Private note could not be saved.') from exc
        turn_output(chat)(ChatOutput('这次心笺未能保存，聊天回复已保留。', is_error=True))
