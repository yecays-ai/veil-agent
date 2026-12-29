"""Render relationship items within their own context budget."""
import re

from veil import prompts
from veil.core.agent_types import semantic_role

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


def _note_line(line):
    """One note line, normalized, without one markdown list marker."""
    return _normal(_NOTE_MARKER.sub('', str(line).strip(), count=1))


def _line(item):
    text = _normal(item.get('text'))
    if item.get('status') == 'uncertain':
        return _UNCERTAIN_PREFIX + text
    return text


def select(items, *, notes='', max_chars=DEFAULT_MAX_CHARS):
    notes_lines = {_note_line(line) for line in str(notes or '').splitlines() if line.strip()}
    kept = []
    seen_text = set()
    dropped = []
    dropped_total = 0
    full = False
    used = 0
    valid_rows = [row for row in items if isinstance(row, dict)]
    active_ids = []

    def note(item_id, reason):
        nonlocal dropped_total, full
        dropped_total += 1
        full |= reason == 'space'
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
        if (item.get('evidence_state') == 'rebutted' and semantic_role(item.get('source')) != 'user'
                and not item.get('locked')):
            note(item_id, 'rebutted')
            continue
        text = _normal(item.get('text'))
        if not text:
            note(item_id, 'empty')
            continue
        active_ids.append(item_id)
        # Approximate matches are safe for withholding vetoed material, not for deduplication:
        # superficially similar rules can contain different subjects, quantities or exceptions.
        if text in notes_lines or text in seen_text:
            note(item_id, 'duplicate')
            continue
        line = _line(item)
        cost = len(line) + bool(kept)
        if used + cost > max_chars:
            note(item_id, 'space')
            continue
        kept.append({
            'id': item_id, 'status': status,
            'source': item.get('source'), 'locked': bool(item.get('locked')),
            'stale_ref': bool(item.get('stale_ref')),
            'chars': len(line), 'line': line,
        })
        seen_text.add(text)
        used += cost

    return {
        'items': kept,
        'dropped': dropped,
        'dropped_more': dropped_total - len(dropped),
        'dropped_total': dropped_total,
        'stored_count': len(valid_rows),
        'active_count': len(active_ids),
        'active_items': active_ids,
        'selected_count': len(kept),
        'chars': used,
        'degraded': full,
        'reason': 'space' if full else '',
    }


def build(profile, profile_cfg=None, *, projection=None):
    """Render this request's relationship base from the same snapshot as the other sections."""
    options = settings(profile_cfg)
    if projection is None and hasattr(profile, 'build_prompt'):
        projection = profile.build_prompt()
    if projection is not None:
        items = projection['relationship_items']
        notes = projection['notes']
        conflicts = projection['cross_section_conflicts']
    else:
        items = profile.relationship_items() if hasattr(profile, 'relationship_items') else []
        notes = ''
        conflicts = []
    chosen = select(items, notes=notes, max_chars=options['max_chars'] if options['enabled'] else 0)
    chosen['cross_section_conflicts'] = conflicts
    chosen.update(text='', header='')
    if not options['enabled']:
        for row in chosen['dropped']:
            if row['reason'] in ('space', 'duplicate'):
                row['reason'] = 'disabled'
        chosen.update(degraded=False, reason='disabled')
    elif chosen['items'] or chosen['degraded']:
        chosen['header'] = prompts.text('memory.relationship_base.header')
        chosen['text'] = '\n'.join(item['line'] for item in chosen['items'])
        if chosen['degraded']:
            chosen['text'] += '\nMore in profile_sheet(section="relationship").'
    elif not chosen['reason']:
        chosen['reason'] = 'nothing_current' if items else 'no_items'
    return chosen


def message(result):
    """The request message for a non-empty base, or None when there is nothing current to carry."""
    if not isinstance(result, dict) or not result.get('text'):
        return None
    return {'role': 'system', 'content': result['header'] + '\n' + result['text']}
