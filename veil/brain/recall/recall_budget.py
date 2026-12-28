"""Fit recalled memories into the shared request budget."""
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


def partial_text(text, fits, pointer=''):
    header = ''
    if text.startswith('[bucket_id:'):
        title, _, text = text.partition('\n')
        header = title + '\n'
    tail = '\n' + pointer if pointer else ''
    kept = []
    for paragraph in filter(str.strip, _PARAGRAPH.split(text)):
        if fits(header + '\n\n'.join([*kept, paragraph]) + tail):
            kept.append(paragraph)
            continue
        if not kept:
            for sentence in sentence_parts(paragraph):
                if not fits(header + '\n\n'.join([*kept, sentence]) + tail):
                    break
                kept.append(sentence)
        break
    return (header + '\n\n'.join(kept).rstrip(), len(kept)) if kept else (None, 0)


def not_shown_text(block):
    header, pointer = block['text'].partition('\n')[0], block.get('pointer') or ''
    return f'{header}\n(The full text was not shown in this request: even one complete sentence does not fit the memory budget. {pointer})'.strip()


def reading_tools(schemas):
    offered = {t.get('function', {}).get('name') for t in schemas or ()}
    return {n: n for n in ('read_memory', 'memory_timeline') if n in offered}


def read_pointer(key, event_id, tools):
    where = ([f'{tools["read_memory"]} with memory_id "{key}"'] if 'read_memory' in tools else []) + (
        [f'{tools["memory_timeline"]} with event_id "{event_id}"'] if event_id and 'memory_timeline' in tools else [])
    return '(Use ' + ' or '.join(where) + ' to read the complete record.)' if where else ''


def matched_excerpt(body, terms, shown, fits):
    visible = shown.lower()
    missing = [term for term in terms if term not in visible]
    if not missing:
        return ''
    for sentence in sentence_parts(body):
        plain = sentence.lower()
        if any(term in plain for term in missing) and fits(sentence):
            return sentence
    return ''


def source_and_story(body, preview, block, fits):
    # A source can describe a situation that its reviewed story later corrected.
    terms = block.get('matches', ())
    related = block.get('related', '')
    match = matched_excerpt(body, terms, '' if related else preview, fits)
    if not related:
        if not match:
            return preview, ''
        first, sep, last = preview.partition('\n\n[…]\n\n')
        combined = sep.join((first, match, last))
        return (combined if sep and fits(combined) else match), ''
    if preview and (not match or match in preview) and fits(preview + '\n\n' + related):
        return preview, related
    source = match or next(sentence_parts(body), '')
    if not source or not fits(source):
        source = preview
    if not source:
        return '', ''
    if not fits(source + '\n\n' + related):
        label, _, story = related.partition('\n')
        end = bookends(story, lambda part: fits(source + '\n\n' + label + '\n' + part))
        related = label + '\n' + end if end else ''
    return source, related


def project_blocks(blocks, space, tools):
    projected = []
    for block in blocks:
        if 'limit' in block:
            directory = block.get('directory', '')
            pointer = read_pointer(block['id'], block.get('event_id'), tools)
            block = {**block, 'pointer': ' '.join(filter(None, (pointer, directory)))}
            limit = min(block['limit'] or MEMORY_READ_PAGE_CHARS, MEMORY_READ_PAGE_CHARS)
            header, _, body = block['text'].partition('\n')
            related = block.get('related', '')
            size = len(body) + (len(related) + 2 if related else 0)
            if pointer and (block['limit'] or space is not None) and not block.get('pinned') and size > limit:
                def within_limit(text, n=limit):
                    return len(text) <= n
                preview = bookends(body, within_limit) if len(body) > limit else body
                body, related = source_and_story(body, preview, block, within_limit)
                block.update(partial=True, not_shown=not body, preview_body=body, related=related)
            if related:
                body += '\n\n' + related
            suffix = block['pointer'] if directory or block.get('partial') else ''
            block['text'] = '\n'.join(filter(None, (header, body, suffix)))
        projected.append(block)
    return projected


def without_recalled_notes(content, entries, selected):
    shown = {it['id']: ' '.join(it['text'].split()) for it in selected if not it.get('not_shown')}
    lines = [item['line'] for item in entries if item['id'] not in shown or
             not all(part.strip() in shown[item['id']] for part in item['body'].split('[…]'))]
    return '\n'.join([content.partition('\n')[0], *lines]) if lines else ''


def fit(blocks, allowance, calibration, *, framing=None):
    if allowance is None:
        return [dict(b, tokens=tokens_for(b['text'], calibration), complete=not b.get('partial')) for b in blocks], []
    ordered = sorted(enumerate(blocks), key=lambda p: p[1].get('priority', 0))
    chosen, dropped, grouped = {}, [], set()
    used, calibration, blank = 0, max(0.15, min(1.0, calibration)), message_bytes('')

    def cost(block, text):
        group = block['group']
        return message_bytes(text) - blank + (2 if group in grouped else framing[group])

    def fits(block, text):
        return math.ceil((used + cost(block, text)) * calibration) <= allowance

    def keep(idx, block, text, **meta):
        nonlocal used
        used += cost(block, text)
        grouped.add(block['group'])
        chosen[idx] = {**block, 'text': text, 'tokens': tokens_for(text, calibration), **meta}

    for idx, block in ordered:
        if fits(block, block['text']):
            keep(idx, block, block['text'], complete=not block.get('partial'))
            continue
        pointer = block.get('pointer') or ''
        tail = '\n' + pointer if pointer else ''
        content = block['text'].removesuffix(tail)
        related = block.get('related', '')
        if related:
            content = content.removesuffix('\n\n' + related)
        header, _, original = content.partition('\n')
        body, pieces = partial_text(content, lambda t, b=block: fits(b, t), pointer)
        preview = body.partition('\n')[2] if body else ''
        excerpt, related = source_and_story(original, preview, block,
            lambda part, b=block, h=header, t=tail: fits(b, h + '\n' + part + t))
        if excerpt:
            text = header + '\n' + excerpt + ('\n\n' + related if related else '') + tail
            keep(idx, block, text, complete=False, paragraphs=pieces if excerpt == preview else 1, related=related)
            continue
        text = not_shown_text(block)
        if fits(block, text):
            keep(idx, block, text, complete=False, not_shown=True)
        else:
            dropped.append({'id': block['id'], 'reason': 'budget', 'tokens': tokens_for(block['text'], calibration)})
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

    blocks_out = project_blocks(blocks_out, space, read_tools)
    plan = {'reason': 'unbudgeted'}
    memory_allowance = history_allowance = auxiliary_allowance = fitting = framing = None
    rendered = messages_for(blocks_out)
    actual = estimate_message_tokens(rendered.values(), calibration)
    if space is not None:
        headers = sum(tokens_for(groups[n], calibration) for n in {b['group'] for b in blocks_out})
        headers = min(headers, actual, max(0, space - protected_tokens))
        plan = split(space - headers, history_tokens, actual - headers, protected_tokens, auxiliary_tokens)
        plan.update(space=space, memory_need=actual, memory=plan['memory'] + headers)
        preview = min((b for b in blocks_out if b.get('preview_body')), key=lambda b: b['priority'], default=None)
        preview_cost = tokens_for(preview['text'], calibration) if preview else 0
        floor = min(actual, max(0, space - protected_tokens), headers + preview_cost)
        increase = max(0, floor - plan['memory'])
        from_history = min(increase, max(0, plan['history'] - protected_tokens))
        plan['history'] -= from_history
        plan['auxiliary'] -= increase - from_history
        memory_allowance = plan['memory'] = plan['memory'] + increase
        if actual > memory_allowance:
            fitting = memory_allowance
            framing = {n: message_bytes(head) for n, head in groups.items()}
    selected, dropped = fit(blocks_out, fitting, calibration, framing=framing)
    by_group = {n: [it for it in selected if it['group'] == n] for n in groups}
    if fitting is not None:
        rendered = messages_for(selected)
        actual = estimate_message_tokens(rendered.values(), calibration)
    if space is not None:
        auxiliary_allowance = min(max(0, int(auxiliary_tokens)), plan['auxiliary'], max(0, space - actual - protected_tokens))
        history_allowance = max(0, int(space) - actual - auxiliary_allowance)
    plan.update(memory_allowance=memory_allowance, memory_used=actual, history_allowance=history_allowance, auxiliary_allowance=auxiliary_allowance)
    return rendered, by_group, dropped, plan
