"""Ticket 355 + P2-1b: natural bubble splitting for assistant replies.

Paragraphs separated by blank lines become separate bubbles (up to MAX_BUBBLES). When a model
outputs one long single paragraph without blank lines, long sentences are split at sentence-ending
punctuation while short adjacent sentences are merged back together. Code fences, inline code,
Markdown links, URLs, and quote lines are kept intact and never cut in the middle.
"""
import re

MAX_BUBBLES = 4
LONG_PARAGRAPH_CHARS = 100
SHORT_SENTENCE_CHARS = 18
_BLANK = re.compile(r'\n[ \t]*\n+')
_PROTECTED = re.compile(r'`[^`]+`|\[[^\]]+\]\([^)]+\)|https?://\S+')


def _protected_spans(text):
    return [(m.start(), m.end()) for m in _PROTECTED.finditer(text)]


def _in_spans(index, spans):
    return any(start <= index < end for start, end in spans)


def _split_long_paragraph(paragraph, limit):
    if len(paragraph) <= LONG_PARAGRAPH_CHARS or any(line.lstrip().startswith('>') for line in paragraph.splitlines()):
        return None
    spans = _protected_spans(paragraph)
    sentences = []
    start = 0
    i = 0
    n = len(paragraph)
    while i < n:
        ch = paragraph[i]
        if _in_spans(i, spans):
            i += 1
            continue
        is_cjk_end = ch in '。！？…'
        is_ascii_end = ch in '.!?' and (i + 1 == n or paragraph[i + 1].isspace())
        # Avoid splitting decimal numbers like 3.14 or version numbers like v1.2
        if ch == '.' and i > 0 and paragraph[i - 1].isdigit() and i + 1 < n and paragraph[i + 1].isdigit():
            is_ascii_end = False
        if is_cjk_end or is_ascii_end:
            j = i + 1
            while j < n and paragraph[j] in '。！？!?…”"\'」』）)':
                j += 1
            piece = paragraph[start:j].strip()
            if piece:
                sentences.append(piece)
            while j < n and paragraph[j].isspace():
                j += 1
            start = j
            i = j
            continue
        i += 1
    tail = paragraph[start:].strip()
    if tail:
        sentences.append(tail)
    if len(sentences) < 2:
        return None

    # Merge very short adjacent sentences so replies don't fragment into tiny 2-word bubbles.
    merged = []
    for sentence in sentences:
        if merged and (len(merged[-1]) <= SHORT_SENTENCE_CHARS or len(sentence) <= SHORT_SENTENCE_CHARS):
            sep = ' ' if merged[-1][-1].isascii() and sentence[0].isascii() else ''
            if len(merged[-1]) + len(sep) + len(sentence) <= LONG_PARAGRAPH_CHARS:
                merged[-1] = merged[-1] + sep + sentence
                continue
        merged.append(sentence)

    if len(merged) < 2:
        return None
    if len(merged) > limit:
        head = merged[:limit - 1]
        tail_parts = merged[limit - 1:]
        joined = tail_parts[0]
        for part in tail_parts[1:]:
            sep = ' ' if joined[-1].isascii() and part[0].isascii() else ''
            joined = joined + sep + part
        return [*head, joined]
    return merged


def split_bubbles(text, limit=MAX_BUBBLES):
    """Return the paragraphs of text as at most limit bubbles; one item when it should not be split."""
    if not isinstance(text, str) or '```' in text or '~~~' in text or limit < 2:
        return [text]
    paragraphs = [part.strip() for part in _BLANK.split(text.strip()) if part.strip()]
    if len(paragraphs) >= 2:
        if len(paragraphs) > limit:
            # Keep the first limit-1 paragraphs as they are; the rest stay together in the last bubble.
            paragraphs = paragraphs[:limit - 1] + ['\n\n'.join(paragraphs[limit - 1:])]
        return paragraphs
    if len(paragraphs) == 1:
        long_parts = _split_long_paragraph(paragraphs[0], limit)
        if long_parts:
            return long_parts
    return [text]
