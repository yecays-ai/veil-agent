"""Rotate comparable recall candidates without collapsing linked stages of an experience."""
import re

from veil.brain.recall.brain_retrieval import cosine, format_hit
from veil.brain.storage.primitives import created_key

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
    for key, lo, hi in (('excerpt_chars', 0, 10_000), ('rotation_candidates', 0, 10_000), ('directory_members', 2, 12)):
        if type(value := raw.get(key)) is int and lo <= value <= hi:
            result[key] = value
    for key in ('dedup', 'directory', 'association_enabled'):
        if type(raw.get(key)) is bool:
            result[key] = raw[key]
    similarity = raw.get('dedup_similarity')
    if type(similarity) in (int, float) and 0 <= similarity <= 1:
        result['dedup_similarity'] = float(similarity)
    if result['excerpt_chars'] and result['excerpt_chars'] < 120:
        result['excerpt_chars'] = 120  # shorter than this cannot carry a recognisable opening
    return result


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
    return sorted(candidates, key=lambda key: (-importance(key), history.get(key, -1)))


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


def select_blocks(normal, opening, snapshot, recall_cfg, *, rotation, judge, widen, wake):
    """Rank IDs, then render the current text from the post-judge snapshot just once."""
    metas, chains, vectors = snapshot['cards'], snapshot.get('chains', {}), snapshot.get('vectors', {})
    candidates = list(dict.fromkeys(normal))
    if widen and not wake:
        candidates = rotate(candidates, metas, rotation)
    threshold = recall_cfg['dedup_similarity']
    event_of, owners = snapshot.get('unique', {}), snapshot.get('owners', {})

    def duplicate(key, kept):
        if not recall_cfg['dedup']:
            return False
        reviewed = owners.get(key, set()).intersection(snapshot.get('reviewed', ()))
        for other in kept:
            if reviewed.intersection(owners.get(other, ())):
                return True
            if key in vectors and other in vectors:
                try:
                    if cosine(vectors[key], vectors[other]) >= threshold:
                        return True
                except ValueError:
                    continue
        return False

    kept, dropped = [], []
    for key in candidates:
        if duplicate(key, kept):
            dropped.append({'id': key, 'reason': 'same_event'})
        else:
            kept.append(key)
    vector_hits = set(kept).intersection(judge.get('vector', ()))
    pinned_keys = {key for key in set(kept).union(opening)
                   if metas[key]['pinned'] or '核心准则' in (opening.get(key) or '')
                   or (key not in vector_hits and '核心准则' in (metas[key]['title'] or ''))}
    if not wake and (judge.get('reason') == 'breaker_open' or judge['status'] == 'failed'):
        dropped.extend({'id': k, 'reason': 'judge_unavailable'} for k in kept[3:] if k not in pinned_keys)
        kept = kept[:3] + [k for k in kept[3:] if k in pinned_keys]
    # Ordinary opening memories have already been offered to the chat judge.
    ordered = [k for k in opening if k in pinned_keys]
    if wake or judge['status'] not in ('chosen', 'empty'):
        ordered.extend(rotate([k for k in opening if k not in pinned_keys], metas, rotation))
    opening_shown = []
    for key in ordered:
        if key not in kept and not duplicate(key, kept + opening_shown):
            opening_shown.append(key)
    limit = recall_cfg['excerpt_chars']

    def resolved(key):
        event_id = event_of.get(key) or ''
        story = snapshot.get('stories', {}).get(event_id)
        if story and key in snapshot.get('own', ()):
            return f'[bucket_id:{key}]\n{story}', event_id
        meta = metas[key]
        body = meta['body'] or ''
        if key in vector_hits:
            text = f'[bucket_id:{key}]\n{body.strip()}'
        else:
            text = format_hit({'id': key, 'title': meta['title'] or meta['name'] or '', 'body': body})
        if story and event_id in snapshot.get('reviewed', ()):
            text += f'\n\nRelated reviewed event [{event_id}]:\n{story}'
        return text, event_id

    search_kind = 'relevant' if wake else ('rotation' if widen else 'search')
    blocks = []
    for group, entries in (('recall', kept), ('opening', opening_shown)):
        for index, key in enumerate(entries):
            text, event_id = resolved(key)
            kind = search_kind if group == 'recall' else 'opening'
            pinned = key in pinned_keys
            priority = 10 + index if group == 'recall' else (0 if pinned else 500 + index)
            directory = [(mid, str(row['created'] or ''), str(row['title'] or row['name'] or ''))
                         for mid in chains.get(key, ()) if (row := metas.get(mid))]
            blocks.append({'id': key, 'group': group, 'text': text, 'priority': priority,
                           'source': kind, 'event_id': event_id, 'limit': limit,
                           'directory': directory_line(key, directory, recall_cfg['directory_members'])
                                        if group == 'recall' else '', 'pinned': pinned,
                           'kind': kind})
    return blocks, dropped
