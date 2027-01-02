"""Select local background paragraphs (Lorebook / World Book) from current and recent chat."""
import re
import unicodedata
from pathlib import Path

from veil.paths import atomic_write_bytes
from veil.text_search import ENGLISH_STOPWORDS, tokenize

LIMITS = {'characters': 1500, 'chunk': 700}
CONTEXT_LOG_KEEP = 500
MARKER = re.compile(r'^\s*[\[【]\s*(?:常驻|core)\s*[\]】]\s*', re.I)
KEYWORD_LINE = re.compile(r'^[ \t]*(?:关键词|关键字|keywords?)[ \t]*[:：][ \t]*(.*)$', re.I | re.M)
LATIN_KEYWORD = re.compile(r"^[A-Za-z0-9À-ɏ\s'’.-]+$")


def normalize(text):
    return unicodedata.normalize('NFKC', text).lower()


# Background anchors exclude generic conversational words; retain the old English recall behavior.
_BACKGROUND_COMMON = ENGLISH_STOPWORDS | frozenset('any get got been lately better recently things thing today days feel feeling come mind show like some up yet properly managed happening holding follow unsure safe happy healthy calm fine'.split())


def _terms(text):
    words = {tok for tok in tokenize(normalize(text), stopwords_enabled=True)
             if tok not in _BACKGROUND_COMMON and (len(tok) >= 3 if tok.isascii() else len(tok) >= 2)}
    for word in tuple(words):
        if word in ('slept', 'taught'):
            words.add({'slept': 'sleep', 'taught': 'teach'}[word])
        base = word[:-3] if len(word) > 5 and word.endswith('ing') else word[:-2] if len(word) > 4 and word.endswith('ed') else ''
        if base and base.isascii() and base.isalpha():
            words.update((base, base + 'e'))
            if re.search(r'([bcdfghjklmnpqrtvwxyz])\1$', base):
                words.add(base[:-1])
    return words - _BACKGROUND_COMMON


def parse_paragraph(raw):
    marked = bool(MARKER.match(raw))
    text = MARKER.sub('', raw, count=1) if marked else raw
    keywords = {}
    for line in KEYWORD_LINE.findall(text):
        for part in re.split(r'[,，、;；]+', line):
            key = re.sub(r'\s+', ' ', normalize(part)).strip()
            if key:
                keywords.setdefault(key, part.strip())
    return marked, KEYWORD_LINE.sub('', text).strip(), list(keywords.values())


def split_background(text):
    """Return (core paragraphs, retrievable paragraphs). Numbering is 1-based paragraph order."""
    core, retrievable = [], []
    raw = [part.strip() for part in re.split(r'\n[ \t]*\n+', text.replace('\r\n', '\n').replace('\r', '\n'))]
    for index, part in enumerate((p for p in raw if p), 1):
        marked, body, keywords = parse_paragraph(part)
        if not body:
            continue
        (core if marked else retrievable).append(
            {'index': index, 'text': body, **({} if marked else {'keywords': keywords})}
        )
    return core, retrievable


def chunk_paragraph(paragraph):
    """A paragraph that fits the budget is one chunk; a longer one splits on sentence boundaries."""
    make = lambda text, part: {'paragraph': paragraph['index'], 'part': part, 'text': text.strip(), 'order': paragraph['index'] * 1000 + part}
    if len(paragraph['text']) <= LIMITS['characters']:
        return [make(paragraph['text'], 0)], 0
    chunks, current, skipped = [], '', 0
    for sentence in (p for p in re.split(r'(?<=[。！？!?])|(?<=\.\s)|(?<=\n)', paragraph['text']) if p.strip()):
        if len(sentence.strip()) > LIMITS['characters']:
            if current.strip():
                chunks.append(make(current, len(chunks)))
            current, skipped = '', skipped + len(sentence.strip())
            continue
        if current and len(current) + len(sentence) > LIMITS['chunk']:
            chunks.append(make(current, len(chunks)))
            current = ''
        current += sentence
    if current.strip():
        chunks.append(make(current, len(chunks)))
    return chunks, skipped


def keyword_hit(haystack, keyword):
    """ASCII keywords require word boundaries; CJK keywords match as substrings."""
    needle = re.sub(r'\s+', ' ', normalize(keyword)).strip()
    if not needle:
        return False
    if not LATIN_KEYWORD.match(needle):
        return needle in haystack
    return re.search(r'(?<![^\W_])' + re.escape(needle) + r'(?![^\W_])', haystack) is not None


def select_background(retrievable, current, recent):
    """Rank chunks by explicit keywords first, then shared tokens with current / recent turns."""
    if not retrievable:
        return [], 0
    now_text, recent_text_norm = normalize(current), normalize(recent)
    cur_terms, rec_terms = _terms(current), (_terms(recent) if recent else set())
    ranked, skipped_total = [], 0
    for paragraph in retrievable:
        chunks, skipped = chunk_paragraph(paragraph)
        skipped_total += skipped
        if not chunks:
            continue
        now_kw = [k for k in paragraph['keywords'] if keyword_hit(now_text, k)]
        rec_kw = [k for k in paragraph['keywords'] if keyword_hit(recent_text_norm, k)]
        kw_band = 3 if now_kw else 1 if rec_kw else 0
        keywords = now_kw or rec_kw
        hits = []
        for chunk in chunks:
            tokens = _terms(chunk['text'])
            now_n, rec_n = len(cur_terms & tokens), len(rec_terms & tokens)
            band = 2 if now_n else 1 if rec_n >= 2 else 0
            if band:
                hits.append({'chunk': chunk, 'band': max(band, kw_band), 'score': now_n * 2 + rec_n,
                             'via': 'keyword+text' if kw_band >= band else 'text', 'keywords': keywords})
        if not hits and kw_band:
            hits.append({'chunk': chunks[0], 'band': kw_band, 'score': 0, 'via': 'keyword', 'keywords': keywords})
        ranked.extend(hits)
    ranked.sort(key=lambda item: (-item['band'], -item['score'], item['chunk']['order']))
    chosen, characters = [], 0
    for item in ranked:
        if any(other['chunk']['text'] == item['chunk']['text'] for other in chosen):
            continue
        added = len(item['chunk']['text']) + (2 if chosen else 0)
        if characters + added <= LIMITS['characters']:
            chosen.append(item)
            characters += added
    chosen.sort(key=lambda item: item['chunk']['order'])
    return chosen, skipped_total


def message_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(p.get('text', '') for p in content if isinstance(p, dict) and isinstance(p.get('text'), str))
    return ''


def recent_text(history):
    """The last two rounds (user and assistant messages)."""
    users = [i for i, m in enumerate(history) if m.get('role') == 'user']
    start = users[-2] if len(users) >= 2 else (users[0] if users else len(history))
    return '\n'.join(message_text(m.get('content')) for m in history[start:] if m.get('role') in ('user', 'assistant'))


def background_path(persona_path):
    persona_path = Path(persona_path)
    return persona_path.with_name(persona_path.stem + '.background.md')


def background_context(path, current, history):
    """Return (system message or None, log details). Missing or unreadable file means no background."""
    details = {'paragraphs': [], 'core': [], 'characters': 0}
    if not path:
        return None, details
    try:
        text = Path(path).read_text(encoding='utf-8-sig')
    except OSError:
        return None, details
    core, retrievable = split_background(text)
    chosen, skipped = select_background(retrievable, current, recent_text(history))
    entries, previous = [item['text'] for item in core], None
    for item in chosen:
        chunk = item['chunk']
        if previous and previous['paragraph'] == chunk['paragraph'] and chunk['part'] == previous['part'] + 1:
            entries[-1] += '\n' + chunk['text']
        else:
            entries.append(chunk['text'])
        previous = chunk
        details['paragraphs'].append({'n': chunk['paragraph'], 'via': item['via'], 'keywords': item['keywords']})
    details['core'] = [item['index'] for item in core]
    if skipped:
        details['skipped_oversize_characters'] = skipped
    if not entries:
        return None, details
    content = '[background]\n' + '\n\n'.join(entries)
    details['characters'] = len(content)
    return {'role': 'system', 'content': content}, details


def append_context_log(store, character_id, row, keep=CONTEXT_LOG_KEEP):
    """Append one row to <role>/context-log.jsonl and keep only the newest `keep` rows."""
    name = f'{character_id}/context-log.jsonl'
    store.append(name, row)
    path = store.root / name
    with store.mutex:
        lines = path.read_bytes().splitlines(keepends=True)
        if len(lines) > keep + keep // 5:
            atomic_write_bytes(path, b''.join(lines[-keep:]), mode=None, sync_parent=False)


def request_kind(chat, autonomy):
    if autonomy:
        bg = getattr(chat, 'bg', None)
        return 'glance' if (bg and bg.is_glance) else 'autonomy'
    return 'chat'
