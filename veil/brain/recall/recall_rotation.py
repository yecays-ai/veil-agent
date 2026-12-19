"""Automatic recall ordering, event deduplication and bounded rendering.

Pure helpers used by `memory_agent.Memory.context()`. Nothing here rewrites a memory: it only
decides which of the retrieved candidates are shown this turn, and how much of each.

- Same event: two candidates count as one event (a repeat) when their stored content vectors have
  cosine similarity at least `dedup_similarity`; only the first is shown.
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
HISTORY_LIMIT = 400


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


def same_event(a, b, vectors, threshold, cosine):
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


def directory_line(key, entries, size):
    """One line listing the other memories of the experience `key` belongs to: date and title only, oldest first,
    at most `size` of them around `key`. `entries` are (memory_id, created, title). Empty when `key` stands alone.

    Reading instructions are added when the request's actual tools are known."""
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
    return ('(This memory is one stage of a longer experience, oldest first: ' + more
            + ' → '.join(parts) + after + '. Titles and dates only.)')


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
    separator = '\n\n[…]\n\n'
    if len(paragraphs) > 2:
        for count in (2, 1):
            preview = paragraphs[0] + separator + '\n\n'.join(paragraphs[-count:])
            if len(preview) < len(text) and fits(preview):
                return preview

    # A long final paragraph can contain many short sentences. Grow the
    # suffix backwards without cutting a sentence or repeating the opening.
    start = next(sentence_parts(paragraphs[0]), '')
    sentences = list(sentence_parts(paragraphs[-1]))
    if len(paragraphs) == 1:
        sentences = sentences[1:]
    if not sentences:
        return start if fits(start) else ''
    prefix = start + separator if fits(start + separator + sentences[-1]) else ''
    tail = ''
    end = len(paragraphs[-1])
    for sentence in reversed(sentences):
        end = paragraphs[-1].rindex(sentence, 0, end)
        candidate = paragraphs[-1][end:]
        if not fits(prefix + candidate):
            break
        tail = candidate
    if tail:
        return prefix + tail
    return start if fits(start) else ''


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


def select_blocks(normal, opening_visible, metas, vectors, ledger, stories, recall_cfg, *,
                  rotation, judge_status, widen, wake, make_directories):
    """Choose visible stories and their order without mutating recall or delivery state."""
    from veil.brain.recall.brain_retrieval import cosine, format_hit

    candidates = list(dict(normal).items())
    if widen and not wake:
        candidates = rotate(candidates, metas, rotation)
    threshold = recall_cfg['dedup_similarity']
    event_of, owners, own_ids = ledger['unique'], ledger['owners'], ledger['own']

    def duplicate(key, kept):
        # Two events claiming the same fragment don't own its meaning unless a reviewed story covers it.
        if not recall_cfg['dedup']:
            return None
        if key in own_ids:
            event_id = event_of.get(key) or ''
            if (stories.get(event_id) or {}).get('story') and any(
                    other in own_ids and event_of.get(other) == event_id for other, _ in kept):
                return 'same_event'
        mine = owners.get(key) or frozenset()
        for other, _ in kept:
            shared = mine & (owners.get(other) or frozenset())
            if shared and any((stories.get(owner_id) or {}).get('authoritative')
                              for owner_id in shared):
                return 'same_event'
        if any(same_event(key, other, vectors, threshold, cosine) for other, _ in kept):
            return 'same_event'
        return None

    kept, dropped = [], []
    for key, body in candidates:
        if reason := duplicate(key, kept):
            dropped.append({'id': key, 'reason': reason})
        else:
            kept.append((key, body))
    pinned_keys = {key for key, body in kept + opening_visible if '核心准则' in body.split('\n', 1)[0]
                   or metas[key]['pinned']}
    if opening_visible:
        pinned = [item for item in opening_visible if item[0] in pinned_keys]
        # Ordinary opening memories already had their chance in the relevance pool.
        judged_chat = not wake and judge_status in ('chosen', 'empty')
        rest = [] if judged_chat else [item for item in opening_visible if item not in pinned]
        recalled_keys = {other for other, _ in kept}
        opening_shown = []
        for key, body in pinned + rotate(rest, metas, rotation):
            # A memory also recalled this turn is shown once, as the (fresher) recall.
            if key not in recalled_keys and not duplicate(key, kept + opening_shown):
                opening_shown.append((key, body))
    else:
        opening_shown = []
    limit = recall_cfg['excerpt_chars']

    def resolved(key, body):
        event_id = event_of.get(key) or ''
        meta = metas[key]
        current = meta['body'] or ''
        if body.startswith(f'[bucket_id:{key}]\n'):
            text = f'[bucket_id:{key}]\n{current.strip()}'
        else:
            text = format_hit({'id': key, 'title': meta['title'] or meta['name'] or '', 'body': current})
        if event_id:
            story_row = stories.get(event_id) or {}
            story = story_row.get('story') or ''
            # Only an owner or a reviewed imported story can replace a fragment.
            if story and (key in own_ids or story_row.get('authoritative')):
                text = f'[bucket_id:{key}]\n{story}'
                return text, event_id, story.split() == current.split()
        return text, event_id, True

    directories = make_directories(kept) if recall_cfg['directory'] else {}
    search_kind = 'relevant' if wake else ('rotation' if widen else 'search')
    blocks = []
    for group, entries in (('recall', kept), ('opening', opening_shown)):
        for index, (key, body) in enumerate(entries):
            text, event_id, covers_current = resolved(key, body)
            kind = search_kind if group == 'recall' else 'opening'
            pinned = key in pinned_keys
            priority = 10 + index if group == 'recall' else (0 if pinned else 500 + index)
            blocks.append({'id': key, 'group': group, 'text': text, 'priority': priority,
                           'source': kind, 'event_id': event_id, 'limit': limit,
                           'directory': directories.get(key, ''), 'pinned': pinned,
                           'covers_current': covers_current, 'kind': kind})
    return blocks, dropped
