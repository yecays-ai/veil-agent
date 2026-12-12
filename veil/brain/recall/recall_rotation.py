"""Automatic recall ordering, event deduplication and bounded rendering.

Pure helpers used by `memory_agent.Memory.context()`. Nothing here rewrites a memory: it only
decides which of the retrieved candidates are shown this turn, and how much of each.

- Same event: two candidates count as one event (a repeat) when linked as `same_event` or their
  stored content vectors are at least `dedup_similarity` apart; only the first is shown.
- Stages (ticket 369): memories joined by `continuation_of`, `continues` or link_to notes are
  different stages of one experience, not repeats. Each may be recalled within the shared memory budget.
- Rotation (opening and autonomous wakes, whose query does not name a topic): candidates are
  ordered by importance, and among equal importance the one shown longest ago comes first.
- Recall budgets reuse these passage boundaries for long previews. Old ``excerpt_chars`` settings
  still use their configured cut and explicit read pointer.
"""
import re
from datetime import datetime, timezone

DEFAULTS = {
    'dedup': True,
    'dedup_similarity': 0.88,
    'excerpt_chars': 0,
    'rotation_candidates': 8,
    'directory': True,
    'directory_members': 6,
    'association_enabled': True,
}
EVENT_LINKS = frozenset({'same_event', 'continuation_of', 'continues'})   # everything that joins an experience
REPEAT_LINKS = frozenset({'same_event'})                                # the same thing twice: shown once
HISTORY_LIMIT = 400


def blocks(text):
    """Split a recall response into its memory ID blocks."""
    matches = list(re.finditer(r'\[bucket_id:([\w-]+)\]', text))
    return [(m.group(1), text[m.start():matches[i + 1].start() if i + 1 < len(matches) else len(text)])
            for i, m in enumerate(matches)]


def settings(memory_cfg):
    """`[memory.recall]` with defaults; a bad value falls back to its default, never raises."""
    raw = (memory_cfg or {}).get('recall')
    raw = raw if isinstance(raw, dict) else {}
    result = dict(DEFAULTS)
    if raw.get('enabled') is False:
        return {**result, 'dedup': False, 'excerpt_chars': 0,
                'rotation_candidates': 0, 'directory': False,
                'association_enabled': False}
    for key in ('excerpt_chars', 'rotation_candidates'):
        value = raw.get(key)
        if type(value) is int and 0 <= value <= 10_000:
            result[key] = value
    for key in ('dedup', 'directory'):
        if type(raw.get(key)) is bool:
            result[key] = raw[key]
    members = raw.get('directory_members')
    if type(members) is int and 2 <= members <= 12:
        result['directory_members'] = members
    similarity = raw.get('dedup_similarity')
    if type(similarity) in (int, float) and 0 <= similarity <= 1:
        result['dedup_similarity'] = float(similarity)
    if type(raw.get('association_enabled')) is bool:
        result['association_enabled'] = raw['association_enabled']
    if result['excerpt_chars'] and result['excerpt_chars'] < 120:
        result['excerpt_chars'] = 120  # shorter than this cannot carry a recognisable opening
    return result


def front_matter(raw):
    """Scalars and relation links from one Markdown memory record. Unknown shapes are left out."""
    meta = {'links': []}
    if not isinstance(raw, str):
        return meta
    lines = raw.splitlines()
    if not lines or lines[0].strip() != '---':
        return meta
    end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == '---'), len(lines))
    header = lines[1:end]
    meta['body'] = '\n'.join(lines[end + 1:])
    index = 0
    while index < len(header):
        line = header[index]
        key, sep, value = line.partition(':')
        index += 1
        if not sep or line[:1].isspace():
            continue
        key, value = key.strip(), value.strip()
        if key in ('id', 'title', 'name', 'created', 'importance', 'pinned', 'type'):
            meta[key] = value.strip('\'"')
        elif key == 'relation_links' and not value:
            current = None
            while index < len(header) and (header[index][:1].isspace() or header[index].startswith('-')):
                item = header[index].strip()
                index += 1
                if item.startswith('-'):
                    current = {}
                    meta['links'].append(current)
                    item = item[1:].strip()
                name, sep, val = item.partition(':')
                if sep and current is not None:
                    current[name.strip()] = val.strip().strip('\'"')
    try:
        meta['importance'] = int(meta.get('importance', ''))
    except ValueError:
        meta['importance'] = None
    meta['links'] = [(link.get('target_bucket_id'), link.get('type'))
                     for link in meta['links']
                     if link.get('target_bucket_id') and link.get('status', 'active') == 'active']
    return meta


def linked_as_event(a, b, metas, kinds=REPEAT_LINKS):
    for left, right in ((a, b), (b, a)):
        for target, kind in metas.get(left, {}).get('links', []):
            if target == right and kind in kinds:
                return True
    return False


def same_event(a, b, metas, vectors, threshold, cosine):
    if linked_as_event(a, b, metas):
        return True
    if a in vectors and b in vectors:
        try:
            return cosine(vectors[a], vectors[b]) >= threshold
        except ValueError:
            return False
    return False


def experience_chain(key, neighbours, limit=12):
    """Ticket 365: every memory reachable from `key` through same-experience links, `key` first, at most `limit`.
    `neighbours(id)` returns the ids linked to one memory in either direction."""
    order = [key]
    seen = {key}
    for node in order:
        for other in sorted(neighbours(node)):
            if other not in seen and len(seen) < limit:
                seen.add(other)
                order.append(other)
    return order


def created_key(created):
    """Sort key for a memory's creation time. Whole timestamps, so stages written on the same day keep the order
    they happened in; a bare date or something unreadable still sorts (by its text) instead of raising."""
    try:
        moment = datetime.fromisoformat(created)
    except (TypeError, ValueError):
        return (1, 0.0, str(created))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (0, moment.timestamp(), '')


def directory_line(key, entries, size, event_id=''):
    """One line listing the other memories of the experience `key` belongs to: date and title only, oldest first,
    at most `size` of them around `key`. `entries` are (memory_id, created, title). Empty when `key` stands alone.

    Ticket 419: when the memory is part of an event, the line also names the event id and says how to
    read the whole experience, so a story glimpsed through one stage can be recovered on demand."""
    if len(entries) < 2:
        return ''
    year = next((created[:4] for memory_id, created, _ in entries if memory_id == key and created), '')
    ordered = sorted(entries, key=lambda item: (not item[1], created_key(item[1]), item[0]))
    position = next(index for index, item in enumerate(ordered) if item[0] == key)
    start = max(0, min(position - size // 2, len(ordered) - size))
    parts = []
    for memory_id, created, title in ordered[start:start + size]:
        date = created[:10] if created[:4] != year else created[5:10]
        label = ' '.join(part for part in (date, ' '.join(title.split())[:24]) if part) or memory_id
        parts.append(f'{label} (this one)' if memory_id == key else f'{label} [{memory_id}]')
    more = '…' if start else ''
    after = ' → …' if start + size < len(ordered) else ''
    line = ('(This memory is one stage of a longer experience, oldest first: ' + more
            + ' → '.join(parts) + after + '. Titles and dates only; memory_read an ID to read that stage.')
    if event_id:
        line += (f' The whole experience can be read with memory_timeline, event_id "{event_id}";'
                 ' read it before answering about what came later.')
    return line + ')'


def rotate(candidates, metas, history):
    """Higher importance first; among equals, the one shown longest ago (or never) first."""
    def importance(key):
        value = metas.get(key, {}).get('importance')
        return value if type(value) is int else 0
    order = {key: index for index, (key, _) in enumerate(candidates)}
    return sorted(candidates, key=lambda item: (-importance(item[0]), history.get(item[0], -1), order[item[0]]))


_SENTENCE_END = re.compile(r'''[.!?](?:["’”'»）)\]}」』】〕］〉》]+|(?=\s|$))|[。！？]["’”'»）)\]}」』】〕］〉》]*''')


def sentence_parts(text):
    """Complete sentences keep closing quotes; a wrapped line is not an ending."""
    start = 0
    for match in _SENTENCE_END.finditer(text):
        piece = text[start:match.end()].strip()
        if piece:
            yield piece
        start = match.end()
    tail = text[start:].strip()
    if tail:
        yield tail


# Shared with the native reader: automatic recall offers a preview of records
# that would need paging anyway, without introducing another size setting.
MEMORY_READ_PAGE_CHARS = 1000


def bookends(text, fits):
    """Keep complete passages from both ends, clearly marking the omitted middle."""
    paragraphs = [part.strip() for part in re.split(r'\n\s*\n', text) if part.strip()]
    if not paragraphs:
        return ''
    opening = paragraphs[0] if len(paragraphs) > 1 else ''
    ending = '\n\n'.join(paragraphs[-2:] if len(paragraphs) > 2 else paragraphs[-1:])
    end = list(sentence_parts(paragraphs[-1]))
    start = next(iter(sentence_parts(paragraphs[0])), '')
    separator = '\n\n[…]\n\n'

    def pair(first, last):
        return first + separator + last

    candidates = ([pair(opening, ending), pair(opening, paragraphs[-1])] if len(paragraphs) > 2 else [])
    if start and end and start != end[-1]:
        candidates.append(pair(start, end[-1]))
    candidates.extend((ending, paragraphs[-1], end[-1] if end else '', start))
    return next((part for part in candidates if part and len(part) < len(text) and fits(part)), '')


def _cut_on_boundary(text, limit):
    """The longest run of whole paragraphs (or, when the first paragraph is too long, whole
    sentences) that is not over ``limit`` characters. Never cuts mid-sentence. Chinese sentence
    punctuation splits on its own; English punctuation still needs the following whitespace."""
    if limit <= 0:
        return ''
    kept = []
    used = 0
    for paragraph in re.split(r'\n\s*\n', text):
        if not paragraph.strip():
            continue
        cost = len(paragraph) + (2 if kept else 0)
        if used + cost <= limit:
            kept.append(paragraph)
            used += cost
            continue
        if not kept:
            for sentence in sentence_parts(paragraph):
                if not sentence.strip():
                    continue
                cost = len(sentence) + (1 if kept else 0)
                if used + cost > limit:
                    break
                kept.append(sentence)
                used += cost
        break
    return '\n\n'.join(kept).rstrip()


def excerpt(key, body, meta, limit, event_id=''):
    """The whole memory by default; a legacy character limit still cuts, but only on a boundary.

    ``limit`` 0 means no per-memory cap. When a number is set (an old config), the opening is kept
    only up to that many characters, at a paragraph or sentence boundary, followed by a pointer to
    the read tools so the rest is never lost. If not even one whole sentence fits, no original text
    is sent: the block carries only the header, a plain "not shown" note and the exact read pointer.
    """
    if not limit or len(body) <= limit:
        return body
    header, _, text = body.partition('\n')
    title = meta.get('title') or meta.get('name') or ''
    created = (meta.get('created') or '')[:10]
    label = ' · '.join(part for part in (title, created) if part)
    cut = _cut_on_boundary(text, max(1, limit - len(header) - len(label) - 1))
    where = 'memory_read with memory_id "%s"' % key
    if event_id:
        where += ' (or memory_timeline with event_id "%s" for the whole experience)' % event_id
    label_line = f'{header}{(" " + label) if label else ""}'
    if not cut:
        return (f'{label_line}\n(The full text was not shown: even one complete sentence does not '
                f'fit the configured character limit. Use {where} to read it.)')
    return (f'{label_line}\n{cut}\n'
            f'(Only the beginning is shown because of the configured character limit. Use {where} '
            'for the rest.)')


class Cooldown:
    """Turn counter and the last turn each memory was shown automatically. IDs only, no text."""

    def __init__(self, state=None):
        state = state if isinstance(state, dict) else {}
        turn = state.get('turn')
        self.turn = turn if type(turn) is int and turn >= 0 else 0
        last = state.get('last')
        self.last = {key: value for key, value in (last.items() if isinstance(last, dict) else [])
                     if isinstance(key, str) and type(value) is int and 0 <= value <= self.turn}
        # Old association fields are intentionally ignored; `last` remains readable across upgrades.

    def mark(self, keys):
        for key in keys:
            self.last.pop(key, None)
            self.last[key] = self.turn
        while len(self.last) > HISTORY_LIMIT:
            self.last.pop(next(iter(self.last)))

    def forget(self, key):
        self.last.pop(key, None)

    def snapshot(self):
        return {'turn': self.turn, 'last': dict(self.last)}
