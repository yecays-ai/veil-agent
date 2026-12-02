"""Ticket 355 + P2-1: natural bubble splitting for assistant replies.

Peter decides his own bubbles: in a normal reply every line he presses Enter on becomes one bubble.
There is no bubble count cap, no length threshold and no punctuation heuristic. Blank lines add
nothing, a fenced code block stays one bubble as written, and consecutive quote lines stay together
while ordinary lines around them still split. ``limit`` exists only for tool calls that still have a
send-count budget: extra bubbles merge into the last one so no text is dropped.
"""

MAX_TOOL_BUBBLES = 4


def _line_bubbles(text):
    bubbles = []
    block = []
    fence = None
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if fence is not None:
            block.append(line)
            if stripped.startswith(fence):
                bubbles.append('\n'.join(block))
                block = []
                fence = None
            continue
        if stripped.startswith('```') or stripped.startswith('~~~'):
            if block:
                bubbles.append('\n'.join(block))
                block = []
            fence = stripped[:3]
            block = [line]
            continue
        if stripped.startswith('>'):
            block.append(stripped)
            continue
        if block:
            bubbles.append('\n'.join(block))
            block = []
        if stripped:
            bubbles.append(stripped)
    if block:
        bubbles.append('\n'.join(block))
    return bubbles


def split_bubbles(text, limit=None):
    """Return one bubble per line of text.

    Ordinary replies pass no limit, so Peter's own line breaks are kept exactly. A tool call that
    still has a send-count budget passes ``limit``, and the extra bubbles are joined into the last
    one instead of being dropped.
    """
    if not isinstance(text, str):
        return [text]
    if limit is not None and limit < 2:
        return [text]
    bubbles = _line_bubbles(text)
    if len(bubbles) < 2:
        return [text]
    if limit is not None and len(bubbles) > limit:
        return [*bubbles[:limit - 1], '\n\n'.join(bubbles[limit - 1:])]
    return bubbles
