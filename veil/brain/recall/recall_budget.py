"""Fit recalled memories into the shared request budget."""
from bisect import bisect_right
import math
import re

from veil.brain.recall.recall_rotation import MEMORY_READ_PAGE_CHARS, bookends, sentence_parts
from veil.core.facts import estimate_message_tokens, message_request_bytes

_PARAGRAPH = re.compile(r'\n\s*\n')


def message_bytes(text):
    return message_request_bytes({'role': 'system', 'content': text})


def tokens_for(text, calibration):
    return estimate_message_tokens([{'role': 'system', 'content': text}], calibration)


def protected_recent_tokens(history_events, calibration):
    picked, seen_assistant = [], False
    for row in reversed(history_events):
        if row.get('role') not in ('user', 'assistant') or not isinstance(row.get('content'), str):
            continue
        picked.append({'role': row['role'], 'content': row['content']})
        if row['role'] == 'assistant':
            seen_assistant = True
        elif seen_assistant:
            break
    return estimate_message_tokens(picked, calibration)


def split(space, history_need, memory_need, protected, auxiliary_need=0):
    space, history_need, memory_need, auxiliary_need = (max(0, int(v)) for v in (space, history_need, memory_need, auxiliary_need))
    protected = min(max(0, int(protected)), space)
    base = {'history_need': history_need, 'memory_need': memory_need, 'auxiliary_need': auxiliary_need, 'space': space, 'protected': protected}
    if history_need + memory_need + auxiliary_need <= space:
        return {'history': history_need, 'memory': memory_need, 'auxiliary': auxiliary_need, 'reason': 'fits', **base}
    rest, older = space - protected, max(0, history_need - protected)
    total = older + memory_need + auxiliary_need
    h_share, m_share = int(rest * older / total), int(rest * memory_need / total)
    if auxiliary_need <= 0:
        h_share, a_share = rest - m_share, 0
    else:
        a_share = max(0, rest - h_share - m_share)
    return {'history': protected + h_share, 'memory': m_share, 'auxiliary': a_share, 'reason': 'proportional', **base}


def reading_tools(schemas):
    offered = {t.get('function', {}).get('name') for t in schemas or ()}
    return {n: n for n in ('read_memory', 'memory_timeline') if n in offered}


def read_pointer(key, event_id, tools):
    where = ([f'{tools["read_memory"]} with memory_id "{key}"'] if 'read_memory' in tools else []) + (
        [f'{tools["memory_timeline"]} with event_id "{event_id}"'] if event_id and 'memory_timeline' in tools else [])
    return '(Use ' + ' or '.join(where) + ' to read the complete record.)' if where else ''


def matched_excerpt(body, terms, shown, fits):
    """Prefer a whole matching sentence. Mark both cuts in an unbroken passage."""
    visible, plain = shown.lower(), body.lower()
    term = next((t for t in terms if t not in visible and t in plain), '')
    if not term and (shown or not body.strip()):
        return ''
    if term:
        for sentence in sentence_parts(body):
            if term in sentence.lower() and fits(sentence):
                return sentence
    pos = plain.find(term)

    def window(radius):
        start, end = max(0, pos - radius), pos + len(term) + radius
        return ('[…]' if start else '') + body[start:end] + ('[…]' if end < len(body) else '')

    size = bisect_right(range(len(body) + 1), False, key=lambda n: not fits(window(n))) - 1
    return window(size) if size >= 0 and (term or size >= min(12, len(body))) else ''


def project(block, space, tools, fits=None):
    """Render from the original once per budget, never reparse a previous preview."""
    header, _, body = block['text'].partition('\n')
    related, directory = block.get('related', ''), block.get('directory', '')
    pointer = read_pointer(block['id'], block.get('event_id'), tools) if 'limit' in block else block.get('pointer', '')
    limit = min(block.get('limit') or MEMORY_READ_PAGE_CHARS, MEMORY_READ_PAGE_CHARS)
    capped = pointer and not block.get('pinned') and (block.get('limit') or space is not None)
    full = body + ('\n\n' + related if related else '')
    suffix = ' '.join(filter(None, (pointer, directory)))
    if fits is None and (not capped or len(full) <= limit):
        return dict(block, text='\n'.join(filter(None, (header, full, suffix if directory else ''))))

    def render(part):
        return '\n'.join(filter(None, (header, part, suffix)))

    def room(part):
        return (not capped or len(part) <= limit) and (not fits or fits(render(part)))

    terms = block.get('matches', ())

    def excerpt(text, allowed):
        if allowed(text):
            return text
        preview = bookends(text, allowed)
        match = matched_excerpt(text, terms, preview, allowed)
        if match and preview and '\n\n[…]\n\n' in preview:
            combined = preview.replace('\n\n[…]\n\n', '\n\n' + match + '\n\n', 1)
            if allowed(combined):
                return combined
        return match or preview

    # Keep a reviewed correction with its source. If both are long, reserve
    # equal space first, then give the story whatever the source did not use.
    source = excerpt(body, lambda part: room(part + '\n\n' + related)) if related else excerpt(body, room)
    if related and not source:
        label, _, story = related.partition('\n')
        bridge = '\n\n' + label + '\n'
        # Charge a second copy only for sizing, including UTF-8 bytes and JSON escaping.
        source = excerpt(body, lambda part: room(part + bridge + part))
        end = excerpt(story, lambda part: room(source + bridge + part)) if source else ''
        related = label + '\n' + end if end else ''
        if not related:
            source = ''
    content = source + ('\n\n' + related if related else '')
    text = render(content or '(Text omitted for space.)')
    return dict(block, text=text, partial=True, not_shown=not source, related=related,
                paragraphs=len(_PARAGRAPH.split(source)) if source else 0)


def without_recalled_notes(content, entries, selected):
    shown = {it['id']: ' '.join(it['text'].split()) for it in selected if not it.get('not_shown')}
    lines = [item['line'] for item in entries if item['id'] not in shown or
             not all(part.strip() in shown[item['id']] for part in item['body'].split('[…]'))]
    return '\n'.join([content.partition('\n')[0], *lines]) if lines else ''


def fit(blocks, allowance, calibration, groups, shorten):
    chosen, dropped, grouped = {}, [], set()
    used, blank = 0, message_bytes('')
    ordered = sorted(enumerate(blocks), key=lambda pair: pair[1].get('priority', 0))
    deferred = []
    for phase in (0, 1):
        for idx, block in (deferred if phase else ordered):
            group = block['group']
            # A JSON newline costs two bytes. Count the group header only once.
            base = used - blank + (2 if group in grouped else message_bytes(groups[group]))

            def fits(text, offset=base):
                return math.ceil((offset + message_bytes(text)) * calibration) <= allowance

            # Keep independent complete hits before stretching an unpinned preview.
            if not phase and not block.get('pinned') and (block.get('partial') or not fits(block['text'])):
                deferred.append((idx, block))
                continue
            if not fits(block['text']):
                short = shorten(idx, fits)
                if not fits(short['text']):
                    dropped.append({'id': block['id'], 'reason': 'budget', 'tokens': tokens_for(block['text'], calibration)})
                    continue
                block = short
            used = base + message_bytes(block['text'])
            grouped.add(group)
            chosen[idx] = block
    return [chosen[i] for i in sorted(chosen)], dropped


def assemble(blocks_out, include_opening, *, space, history_tokens, protected_tokens, auxiliary_tokens, calibration, read_tools):
    from veil import prompts
    groups = {n: prompts.text(f'memory.{n}.head') + '\n'
              for n in (('opening', 'recall') if include_opening else ('recall',))}

    def messages_for(selected):
        rendered = {}
        for name, head in groups.items():
            items = [it['text'] for it in selected if it['group'] == name]
            if items:
                rendered[name] = {'role': 'system', 'content': head + ('\n'.join(items))}
        return rendered

    def project_at(idx, fits=None):
        return project(blocks_out[idx], space, read_tools, fits)

    selected = [project_at(i) for i in range(len(blocks_out))]
    dropped = []
    plan = {'reason': 'unbudgeted'}
    memory_allowance = history_allowance = auxiliary_allowance = None
    rendered = messages_for(selected)
    actual = estimate_message_tokens(rendered.values(), calibration)
    if space is not None:
        headers = sum(tokens_for(groups[n], calibration) for n in {b['group'] for b in selected})
        headers = min(headers, actual, max(0, space - protected_tokens))
        plan = split(space - headers, history_tokens, actual - headers, protected_tokens, auxiliary_tokens)
        plan.update(space=space, memory_need=actual, memory=plan['memory'] + headers)
        preview = min((b for b in selected if b.get('partial') and not b.get('not_shown')), key=lambda b: b['priority'], default=None)
        preview_cost = tokens_for(preview['text'], calibration) if preview else 0
        floor = min(actual, max(0, space - protected_tokens), headers + preview_cost)
        increase = max(0, floor - plan['memory'])
        from_history = min(increase, max(0, plan['history'] - protected_tokens))
        plan['history'] -= from_history
        plan['auxiliary'] -= increase - from_history
        memory_allowance = plan['memory'] = plan['memory'] + increase
        if actual > memory_allowance:
            selected, dropped = fit(selected, memory_allowance, max(0.15, min(1.0, calibration)), groups, project_at)
            rendered = messages_for(selected)
            actual = estimate_message_tokens(rendered.values(), calibration)
        auxiliary_allowance = min(max(0, int(auxiliary_tokens)), plan['auxiliary'], max(0, space - actual - protected_tokens))
        history_allowance = max(0, int(space) - actual - auxiliary_allowance)
    plan.update(memory_allowance=memory_allowance, memory_used=actual, history_allowance=history_allowance, auxiliary_allowance=auxiliary_allowance)
    by_group = {n: [] for n in groups}
    for block in selected:
        block.update(tokens=tokens_for(block['text'], calibration), complete=not block.get('partial'))
        by_group[block['group']].append(block)
    return rendered, by_group, dropped, plan
