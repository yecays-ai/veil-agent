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
    tasks = None
    if isinstance(arguments, dict) and arguments.get('action') == 'detail' and chat.task_tools_enabled:
        tasks = chat.long_tasks.for_thought(arguments.get('thought_id'))
    result = chat.thoughts.invoke(arguments, sources=chat.turn.thought_sources, source=source, tasks=tasks)
    if source and result[1] == '成功' and arguments.get('action') == 'create':
        chat.turn.created_idea = True
    return result


def separate_heart(turn, text):
    return separate_heart_parts(turn, [text])[0] if isinstance(text, str) else text


def separate_heart_parts(turn, parts):
    visible, updates = split_heart_parts(parts)
    apply_heart_updates(turn, updates)
    return visible


def model_reply_text(turn, message):
    text = getattr(message, 'content', message)
    updates = getattr(message, 'heart_updates', None)
    if updates is None:
        return separate_heart(turn, text)
    apply_heart_updates(turn, updates)
    return text or ''


def split_heart_parts(parts):
    """Parse across output items once, keeping each public fragment in its original phase."""
    text = ''.join(parts)
    if '<heart' not in text.lower() and '</heart' not in text.lower():
        return parts, []
    updates, kept, cursor = [], [], 0
    for match in _HEART_RE.finditer(text):
        kept.append((cursor, match.start()))
        body = (match['body'] or '').strip()
        if '<heart' in body.lower():
            updates.clear()
            break  # A nested note makes the rest of the output private.
        updates.append('' if match['clear'] else (body if match['opening'] and match['end'] and body else None))
        cursor = match.end()
    else:
        kept.append((cursor, len(text)))
    pieces, offset = [], 0
    for part in parts:
        end = offset + len(part)
        pieces.append(''.join(text[max(start, offset):min(stop, end)]
                              for start, stop in kept if start < end and stop > offset))
        offset = end
    for i in range(len(pieces)):
        pieces[i] = pieces[i].lstrip()
        if pieces[i]:
            break
    for i in reversed(range(len(pieces))):
        pieces[i] = pieces[i].rstrip()
        if pieces[i]:
            break
    return pieces, updates


def apply_heart_updates(turn, updates):
    if turn is not None and turn.heart_enabled and len(updates) == 1 and updates[0] is not None and updates[0] != turn.heart_note:
        if updates[0] and updates[0] == turn.projected_heart and turn.heart_note is None:
            turn.recorded_heart = updates[0]
        else:
            turn.private_note = {'heart_note': updates[0], 'time': now()}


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
