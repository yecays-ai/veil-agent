"""Ticket 419: one whole-round budget for the memories sent with one request."""
import math
import re

from veil.brain.recall.recall_rotation import MEMORY_READ_PAGE_CHARS, bookends, sentence_parts
from veil.core.facts import estimate_message_tokens, message_request_bytes

_PARAGRAPH = re.compile(r'\n\s*\n')


def ratio(value):
    try:
        return max(0.15, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.4


def message_bytes(text, role='system'):
    return message_request_bytes({'role': role, 'content': text})


def tokens_for(text, calibration):
    return estimate_message_tokens([{'role': 'system', 'content': text}], ratio(calibration))


def label_context(messages, opening, recall, include_opening, emit_empty):
    groups = [(opening, 'memory.opening')] if include_opening and (opening or emit_empty) else []
    if recall or emit_empty:
        groups.append((recall, 'memory.recalled'))
    return {id(msg): (label, {it['id']: it.get('kind', 'search') for it in items}) for msg, (items, label) in zip(messages, groups)}


def tokens_for_messages(messages, calibration):
    return estimate_message_tokens([
        {'role': m.get('role') or 'system', 'content': m.get('content') if isinstance(m.get('content'), str) else ''}
        for m in messages if isinstance(m, dict)
    ], ratio(calibration))


def recent_exchange(history_events):
    picked, seen_assistant = [], False
    for row in reversed(history_events):
        if row.get('role') not in ('user', 'assistant') or not isinstance(row.get('content'), str):
            continue
        picked.append({'role': row['role'], 'content': row['content']})
        if row['role'] == 'assistant':
            seen_assistant = True
        elif seen_assistant:
            break
    return list(reversed(picked))


def protected_recent_tokens(history_events, calibration):
    return tokens_for_messages(recent_exchange(history_events), calibration)


def split(space, history_need, memory_need, protected, auxiliary_need=0):
    space, history_need, memory_need, auxiliary_need = (max(0, int(v)) for v in (space, history_need, memory_need, auxiliary_need))
    protected = min(max(0, int(protected)), space)
    base = {'history_need': history_need, 'memory_need': memory_need, 'auxiliary_need': auxiliary_need, 'space': space, 'protected': protected}
    if history_need + memory_need + auxiliary_need <= space:
        return {'history': history_need, 'memory': memory_need, 'auxiliary': auxiliary_need, 'reason': 'fits', **base}
    rest, older = space - protected, max(0, history_need - protected)
    total = older + memory_need + auxiliary_need
    if total <= 0:
        return {'history': protected, 'memory': 0, 'auxiliary': 0, 'reason': 'protected', **base}
    h_share, m_share = int(rest * older / total), int(rest * memory_need / total)
    if auxiliary_need <= 0:
        h_share, a_share = rest - m_share, 0
    else:
        a_share = max(0, rest - h_share - m_share)
    return {'history': protected + h_share, 'memory': m_share, 'auxiliary': a_share, 'reason': 'proportional', **base}


def _paragraphs(text):
    return [p for p in _PARAGRAPH.split(text) if p.strip()]


def partial_text(text, allowance_tokens, calibration, pointer='', *, accepts=None):
    if not text or (accepts is None and allowance_tokens <= 0):
        return None, 0, False
    header = ''
    if text.startswith('[bucket_id:'):
        header, sep, text = text.partition('\n')
        if not sep or not text:
            return None, 0, False
    prefix, pointer_tail = (header + '\n') if header else '', ('\n' + pointer) if pointer else ''
    fits = lambda cand: accepts(prefix + cand + pointer_tail) if accepts else tokens_for(prefix + cand + pointer_tail, calibration) <= allowance_tokens
    kept = []
    for para in _paragraphs(text):
        if fits('\n\n'.join([*kept, para])):
            kept.append(para)
            continue
        if not kept:
            for sent in sentence_parts(para):
                if fits('\n\n'.join([*kept, sent]) if kept else sent):
                    kept.append(sent)
                else:
                    break
        break
    return (prefix + '\n\n'.join(kept).rstrip(), len(kept), True) if kept else (None, 0, False)


def _first_line(text):
    return text.split('\n', 1)[0] if isinstance(text, str) else ''


def not_shown_text(block):
    header, pointer = _first_line(block.get('text') or ''), block.get('pointer') or ''
    return f'{header}\n(The full text was not shown in this request: even one complete sentence does not fit the memory budget. {pointer})'.strip()


def project(block, limit):
    header, sep, body = block['text'].partition('\n')
    if not sep or block.get('pinned') or len(body) <= limit:
        return block
    preview = bookends(body, lambda part: len(part) <= limit)
    text = '\n'.join(p for p in (header, preview, block['pointer']) if p)
    return {**block, 'text': text, 'partial': True, 'not_shown': not preview, 'preview_body': preview}


def reading_tools(schemas, aliases):
    offered = {t.get('function', {}).get('name') for t in schemas or ()}
    return {n: actual for n in ('memory_read', 'memory_timeline') if (actual := (aliases or {}).get(n, n)) in offered}


def read_pointer(key, event_id, tools):
    where = ([f'{tools["memory_read"]} with memory_id "{key}"'] if 'memory_read' in tools else []) + (
        [f'{tools["memory_timeline"]} with event_id "{event_id}"'] if event_id and 'memory_timeline' in tools else [])
    return '(Use ' + ' or '.join(where) + ' to read the complete record.)' if where else ''


def project_blocks(blocks, space, tools):
    projected = []
    for block in blocks:
        directory, pointer = block.get('directory', ''), read_pointer(block['id'], block.get('event_id'), tools)
        if 'limit' in block:
            block = {**block, 'pointer': ' '.join(filter(None, (pointer, directory)))}
            if pointer and (block['limit'] or space is not None):
                block = project(block, min(block['limit'] or MEMORY_READ_PAGE_CHARS, MEMORY_READ_PAGE_CHARS))
        if directory and 'preview_body' not in block:
            block = {**block, 'text': block['text'] + '\n' + block['pointer']}
        projected.append(block)
    return projected


def recall_preview_cost(blocks, calibration):
    preview = min((b for b in blocks if b.get('preview_body')), key=lambda b: b['priority'], default=None)
    return tokens_for(preview['text'], calibration) if preview else 0


def without_recalled_notes(content, entries, pending):
    shown = {it['id']: ' '.join(it['text'].split()) for it in (pending or {}).get('selected', ()) if not it.get('not_shown')}
    linked = [content.partition('\n')[0], *(line for key, body, line, _ in entries
              if not (key in shown and all(p.strip() in shown[key] for p in body.split('[…]'))))]
    return '\n'.join(linked) if len(linked) > 1 else ''


def fit(blocks, allowance, calibration, *, framing=None):
    if allowance is None:
        return [dict(b, tokens=tokens_for(b['text'], calibration), complete=not b.get('partial')) for b in blocks], []
    ordered = sorted(enumerate(blocks), key=lambda p: p[1].get('priority', 0))
    chosen, oversize, grouped = {}, [], set()
    used, calibration, blank = sum(before for before, _ in framing.values()), ratio(calibration), message_bytes('')

    def cost(block, text):
        empty, start = framing[block['group']]
        return message_bytes(text) - blank + (2 if block['group'] in grouped else start - empty)

    fits = lambda block, text: math.ceil((used + cost(block, text)) * calibration) <= allowance

    def keep(idx, block, text, **meta):
        nonlocal used
        used += cost(block, text)
        grouped.add(block['group'])
        chosen[idx] = {**block, 'text': text, 'tokens': tokens_for(text, calibration), **meta}

    for idx, block in ordered:
        if fits(block, block['text']):
            keep(idx, block, block['text'], complete=not block.get('partial'))
        else:
            oversize.append((idx, block))
    for idx, block in oversize:
        pointer = block.get('pointer') or ''
        if 'preview_body' in block:
            header = _first_line(block['text'])
            snippet = bookends(block['preview_body'], lambda t: fits(block, '\n'.join((header, t, pointer))))
            body, pieces = (header + '\n' + snippet if snippet else ''), None
        else:
            body, pieces, _ = partial_text(block['text'], allowance, calibration, pointer, accepts=lambda t: fits(block, t))
        if body:
            keep(idx, block, body + ('\n' + pointer if pointer else ''), complete=False, paragraphs=pieces)
            break
        if (text := not_shown_text(block)) and fits(block, text):
            keep(idx, block, text, complete=False, not_shown=True)
    return ([chosen[i] for i in sorted(chosen)],
            [{'id': b['id'], 'reason': 'budget', 'tokens': tokens_for(b['text'], calibration)} for i, b in oversize if i not in chosen])


def assemble(blocks_out, include_opening, *, space, history_tokens, protected_tokens, auxiliary_tokens, calibration, read_tools):
    from veil import prompts
    groups = {n: (prompts.text(f'memory.{n}.head') + '\n', prompts.text(f'memory.{n}.empty'))
              for n in (('opening', 'recall') if include_opening else ('recall',))}
    emit_empty = True

    def messages_for(selected):
        by_group = {n: [] for n in groups}
        for it in selected:
            by_group[it['group']].append(it['text'])
        return [{'role': 'system', 'content': head + ('\n'.join(by_group[n]) or empty)}
                for n, (head, empty) in groups.items() if by_group[n] or emit_empty]

    overhead = tokens_for_messages(messages_for([]), calibration)
    if space is not None and space < protected_tokens + overhead:
        emit_empty, overhead = False, 0
    blocks_out, plan = project_blocks(blocks_out, space, read_tools), {'reason': 'unbudgeted'}
    memory_allowance = history_allowance = auxiliary_allowance = fitting = framing = None
    if space is not None:
        full_need = tokens_for_messages(messages_for(blocks_out), calibration)
        memory_need = max(0, full_need - overhead)
        plan = split(max(0, space - overhead), history_tokens, memory_need, protected_tokens, auxiliary_tokens)
        plan.update(space=space, memory_need=memory_need + overhead, memory=plan['memory'] + overhead, fixed_overhead=overhead)
        floor = min(memory_need, max(0, space - overhead - protected_tokens), recall_preview_cost(blocks_out, calibration))
        increase = max(0, overhead + floor - plan['memory'])
        from_history = min(increase, max(0, plan['history'] - protected_tokens))
        plan['history'] -= from_history
        plan['auxiliary'] -= increase - from_history
        memory_allowance = plan['memory'] = plan['memory'] + increase
        if full_need > memory_allowance:
            fitting = memory_allowance
            framing = {n: (message_bytes(head + empty) if emit_empty else 0, message_bytes(head)) for n, (head, empty) in groups.items()}
    selected, dropped = fit(blocks_out, fitting, calibration, framing=framing)
    messages = messages_for(selected)
    actual = tokens_for_messages(messages, calibration)
    if space is not None:
        auxiliary_allowance = min(max(0, int(auxiliary_tokens)), plan['auxiliary'], max(0, space - actual - protected_tokens))
        history_allowance = max(0, int(space) - actual - auxiliary_allowance)
    plan.update(memory_allowance=memory_allowance, memory_used=actual, history_allowance=history_allowance, auxiliary_allowance=auxiliary_allowance)
    return (messages, [it for it in selected if it.get('group') == 'opening'],
            [it for it in selected if it.get('group') == 'recall'], dropped, plan, emit_empty)
