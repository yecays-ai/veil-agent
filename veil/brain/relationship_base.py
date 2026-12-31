"""Render relationship items within their own context budget."""
import re

from veil import prompts

# Allow 1500 bytes of saved text plus uncertainty markers and separators.
DEFAULT_MAX_CHARS = 1700

DEFAULTS = {'enabled': True, 'max_chars': DEFAULT_MAX_CHARS}
DROP_LIST_LIMIT = 40

_UNCERTAIN_PREFIX = '(not confirmed yet) '
_NOTE_MARKER = re.compile(r'^(?:[-*+•]\s+|\d{1,3}[.)]\s+)')


def settings(profile_cfg):
    """`[profile] relationship_base` with defaults; a bad value falls back, never raises."""
    raw = (profile_cfg or {}).get('relationship_base')
    raw = raw if isinstance(raw, dict) else {}
    result = dict(DEFAULTS)
    if raw.get('enabled') is False:
        result['enabled'] = False
    budgets = (profile_cfg or {}).get('section_budgets')
    stored = budgets.get('relationship') if isinstance(budgets, dict) else None
    stored = stored if type(stored) is int and stored > 0 else 1500
    result['max_chars'] = max(DEFAULT_MAX_CHARS, stored + 200)
    max_chars = raw.get('max_chars')
    if type(max_chars) is int and 80 <= max_chars <= 4000:
        result['max_chars'] = max_chars
    return result


def _normal(text):
    return ' '.join(str(text or '').split())


def paragraphs(text):
    return [part.strip() for part in re.split(r'\n[ \t]*\n', str(text or '')) if part.strip()]


def note_text(text):
    """Normalize whole lines, removing a markdown list marker from each."""
    return _normal(' '.join(_NOTE_MARKER.sub('', line.strip(), count=1)
                            for line in str(text or '').splitlines()))


def matching_note_lines(lines, targets, *, key=None):
    """Match complete contiguous lines, normalizing each list marker only once."""
    matched = set()
    if not targets:
        return matched
    lines = [note_text(line) for line in lines]
    limit = max(map(len, targets))
    for start in range(len(lines)):
        block = ''
        for stop in range(start, len(lines)):
            if lines[stop]:
                block = block + ' ' + lines[stop] if block else lines[stop]
            candidate = key(block) if key else block
            if len(candidate) > limit or not any(t.startswith(candidate) for t in targets):
                break
            if candidate and candidate in targets:
                matched.update(range(start, stop + 1))
    return matched


def select(items, *, notes='', max_chars=DEFAULT_MAX_CHARS):
    notes_lines = [part.splitlines() for part in paragraphs(notes)]
    kept = []
    seen_text = set()
    dropped = []
    full = False
    used = 0
    valid_rows = [row for row in items if isinstance(row, dict)]

    def note(item_id, reason):
        if len(dropped) < DROP_LIST_LIMIT:
            dropped.append({'id': item_id, 'reason': reason})

    for item in sorted(valid_rows, key=lambda row: not row.get("locked")):
        item_id = str(item.get('id') or '')
        status = item.get('status')
        if status == 'outdated':
            note(item_id, 'outdated')
            continue
        if item.get('prompt_vetoed'):
            note(item_id, 'vetoed')
            continue
        text = _normal(item.get('text'))
        if not text:
            note(item_id, 'empty')
            continue
        target = {note_text(item['text'])}
        if text in seen_text or any(matching_note_lines(lines, target) for lines in notes_lines):
            note(item_id, 'duplicate')
            continue
        line = _UNCERTAIN_PREFIX + text if status == 'uncertain' else text
        cost = len(line) + bool(kept)
        if used + cost > max_chars:
            full = True
            note(item_id, 'space')
            continue
        kept.append({'id': item_id, 'status': status, 'line': line})
        seen_text.add(text)
        used += cost

    return {'items': kept, 'dropped': dropped, 'degraded': full}


def build(projection, profile_cfg=None):
    """Render this request's relationship base from the same snapshot as the other sections."""
    options = settings(profile_cfg)
    items, notes = projection['relationship_items'], projection['notes']
    if not options['enabled']:
        return {'items': [], 'reason': 'disabled'}
    chosen = select(items, notes=notes, max_chars=options['max_chars'])
    chosen['cross_section_conflicts'] = projection['cross_section_conflicts']
    if chosen['items'] or chosen['degraded']:
        chosen['header'] = prompts.text('memory.relationship_base.header')
        chosen['text'] = '\n'.join(item['line'] for item in chosen['items'])
        if chosen['degraded']:
            chosen['text'] += '\nMore in profile_sheet(section="relationship").'
    return chosen


def message(result):
    """The request message for a non-empty base, or None when there is nothing current to carry."""
    if not isinstance(result, dict) or not result.get('text'):
        return None
    return {'role': 'system', 'content': result['header'] + '\n' + result['text']}
