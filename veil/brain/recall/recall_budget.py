"""Ticket 419: one whole-round budget for the memories sent with one request.

Why this module exists
----------------------
Before this ticket the request builder trimmed the chat history first and then dropped recalled
memories until the request fit. That protected old memories at the cost of the conversation the
current message depends on, and it could throw away a whole memory after the recall code had
already decided it was relevant. It also meant each recalled memory was cut to a fixed 600
characters and at most three were kept.

This module answers one question for the request builder: given the space that is actually left
after the required request blocks, how much of it should go to the conversation, to optional
auxiliary context and to memories, and which memories fit. It never invents a fixed character or
token cap:

- The total is the provider's own ``max_input_tokens`` minus measured required blocks.
- The newest complete exchange is protected as a measured floor. The rest is divided between the
  older history, the memories and optional auxiliary context in proportion to their measured size.
- A memory that does not fit whole is offered as complete paragraphs (or whole sentences) plus an
  explicit pointer to the read tool, never cut mid-sentence. When not even one whole sentence fits,
  the block carries only its ID and the read pointer, saying plainly that the body was not shown.
- Everything is measured with the same token estimate the request builder uses, including JSON
  escaping and the message framing.

The token arithmetic mirrors ``veil_agent.estimate_message_tokens`` (UTF-8 bytes of the message
JSON + per-message framing, times the same safety calibration). A test asserts the two stay in
step so a later change to one estimator cannot silently drift from the other.
"""
import re

from veil.core.facts import estimate_message_tokens, message_request_bytes
from veil.brain.recall.recall_rotation import MEMORY_READ_PAGE_CHARS, bookends, sentence_parts

def ratio(value):
    """The same clamp veil_agent applies to a calibration value."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.4
    return max(0.15, min(1.0, number))


def message_bytes(text, role='system'):
    """Bytes the provider sees for one single-text message, framed like veil_agent does."""
    return message_request_bytes({'role': role, 'content': text})


def tokens_for(text, calibration):
    """Estimated tokens for one single-text message."""
    return estimate_message_tokens([{'role': 'system', 'content': text}], ratio(calibration))


def label_context(messages, opening, recall, include_opening, emit_empty):
    groups = [(opening, 'memory.opening')] if include_opening and (opening or emit_empty) else []
    if recall or emit_empty:
        groups.append((recall, 'memory.recalled'))
    sources = {id(msg): (label, tuple(item['id'] for item in items))
               for msg, (items, label) in zip(messages, groups)}
    kinds = {item['id']: item.get('kind', 'search') for item in opening + recall}
    return sources, list(kinds), kinds


def tokens_for_messages(messages, calibration):
    """Estimated tokens for several messages, matching veil_agent.estimate_message_tokens."""
    return estimate_message_tokens([
        {'role': message.get('role') or 'system',
         'content': message.get('content') if isinstance(message.get('content'), str) else ''}
        for message in messages if isinstance(message, dict)
    ], ratio(calibration))


def protected_recent_tokens(history_events, calibration):
    """Tokens of the newest complete exchange (her message plus his reply).

    This is the part of the conversation that makes the current message understandable: what she
    just complained about, what he answered, what "she" refers to. It is measured from the actual
    history, so a long or short exchange protects exactly itself instead of a guessed number.
    """
    return tokens_for_messages(recent_exchange(history_events), calibration)


def recent_exchange(history_events):
    picked = []
    seen_assistant = False
    for row in reversed(history_events):
        role = row.get('role')
        content = row.get('content')
        if role not in ('user', 'assistant') or not isinstance(content, str):
            continue
        picked.append({'role': role, 'content': content})
        if role == 'assistant':
            seen_assistant = True
        elif seen_assistant:
            break   # the user message that prompted that reply closes the protected exchange
    return list(reversed(picked))


def split(space, history_need, memory_need, protected, auxiliary_need=0):
    """How many tokens of ``space`` go to history, memories and optional auxiliary context.

    ``space`` is what is left after the required blocks. The newest complete exchange
    (``protected``) is a floor for history: it survives before anything optional is budgeted. When
    all needs fit, each keeps its own. Otherwise the space above the floor is divided in proportion
    to what each actually measured, so neither a flood of memories nor a large optional background
    block can silently erase the recent conversation. The result is non-negative and sums to at
    most ``space``.
    """
    space = max(0, int(space))
    history_need = max(0, int(history_need))
    memory_need = max(0, int(memory_need))
    auxiliary_need = max(0, int(auxiliary_need))
    protected = min(max(0, int(protected)), space)
    if history_need + memory_need + auxiliary_need <= space:
        return {'history': history_need, 'memory': memory_need, 'auxiliary': auxiliary_need,
                'reason': 'fits', 'history_need': history_need, 'memory_need': memory_need,
                'auxiliary_need': auxiliary_need, 'space': space, 'protected': protected}
    rest = space - protected
    older_history = max(0, history_need - protected)
    total = older_history + memory_need + auxiliary_need
    if total <= 0:
        return {'history': protected, 'memory': 0, 'auxiliary': 0,
                'reason': 'protected', 'history_need': history_need, 'memory_need': memory_need,
                'auxiliary_need': auxiliary_need, 'space': space, 'protected': protected}
    history_share = int(rest * older_history / total)
    memory_share = int(rest * memory_need / total)
    if auxiliary_need <= 0:
        history_share = rest - memory_share
        auxiliary_share = 0
    else:
        auxiliary_share = max(0, rest - history_share - memory_share)
    return {'history': protected + history_share, 'memory': memory_share, 'auxiliary': auxiliary_share,
            'reason': 'proportional', 'history_need': history_need, 'memory_need': memory_need,
            'auxiliary_need': auxiliary_need, 'space': space, 'protected': protected}


_PARAGRAPH = re.compile(r'\n\s*\n')


def _paragraphs(text):
    return [part for part in _PARAGRAPH.split(text) if part.strip()]


def _sentences(paragraph):
    return list(sentence_parts(paragraph))


def partial_text(text, allowance_tokens, calibration, pointer=''):
    """The longest run of complete paragraphs/sentences that fits, plus an explicit pointer.

    Returns ``(body, pieces, continues)`` or ``(None, 0, False)`` when not even one whole sentence
    fits. Every candidate is measured with ``tokens_for`` (so JSON escaping, the pointer and the
    message framing are counted), not by raw character count. Nothing is cut mid-sentence: when a
    single sentence is too long, only the caller's pointer (and the block's ID) is sent.
    """
    if allowance_tokens <= 0 or not text:
        return None, 0, False
    header = ''
    if text.startswith('[bucket_id:'):
        header, sep, rest = text.partition('\n')
        text = rest if sep else ''
        if not text:
            return None, 0, False
    prefix = (header + '\n') if header else ''
    pointer_tail = ('\n' + pointer) if pointer else ''

    def fits(candidate):
        return tokens_for(prefix + candidate + pointer_tail, calibration) <= allowance_tokens

    kept = []
    for paragraph in _paragraphs(text):
        candidate = '\n\n'.join(kept + [paragraph])
        if fits(candidate):
            kept.append(paragraph)
            continue
        if not kept:
            for sentence in _sentences(paragraph):
                candidate = ('\n\n'.join(kept + [sentence])) if kept else sentence
                if fits(candidate):
                    kept.append(sentence)
                else:
                    break
        break
    if not kept:
        return None, 0, False
    return prefix + '\n\n'.join(kept).rstrip(), len(kept), True


def _first_line(text):
    return text.split('\n', 1)[0] if isinstance(text, str) else ''


def not_shown_text(block):
    """Header + clear 'body not shown' pointer when not even one full sentence fits."""
    header = _first_line(block.get('text') or '')
    pointer = block.get('pointer') or ''
    return (header + '\n(The full text was not shown in this request: even one complete sentence '
            'does not fit the memory budget. ' + pointer + ')').strip()


def project(block, limit):
    """Reserve the initial preview without rewriting it on later tool steps."""
    header, sep, body = block['text'].partition('\n')
    if not sep or block.get('pinned'):
        return block
    if len(body) <= limit:
        return block
    preview = bookends(body, lambda part: len(part) <= limit)
    text = '\n'.join(part for part in (header, preview, block['pointer']) if part)
    return {**block, 'text': text, 'partial': True, 'not_shown': not preview,
            'preview_body': preview}


def reading_tools(schemas, aliases):
    offered = {tool.get('function', {}).get('name') for tool in schemas or ()}
    return {name: actual for name in ('memory_read', 'memory_timeline')
            if (actual := (aliases or {}).get(name, name)) in offered}


def read_pointer(key, event_id, tools):
    where = [f'{tools["memory_read"]} with memory_id "{key}"'] if 'memory_read' in tools else []
    if event_id and 'memory_timeline' in tools:
        where.append(f'{tools["memory_timeline"]} with event_id "{event_id}"')
    return '(Use ' + ' or '.join(where) + ' to read the complete record.)' if where else ''


def project_blocks(blocks, space, tools):
    projected = []
    for block in blocks:
        directory = block.get('directory', '')
        pointer = read_pointer(block['id'], block.get('event_id'), tools)
        if 'limit' in block:
            block = {**block, 'pointer': ' '.join(filter(None, (pointer, directory)))}
            limit = block['limit']
            if pointer and (limit or space is not None):
                block = project(block, min(limit or MEMORY_READ_PAGE_CHARS, MEMORY_READ_PAGE_CHARS))
        if directory and 'preview_body' not in block:
            block = {**block, 'text': block['text'] + '\n' + block['pointer']}
        projected.append(block)
    return projected


def recall_preview_cost(blocks, calibration):
    """Reserve room for the best usable recall preview, above the newest exchange."""
    preview = min((block for block in blocks if block.get('preview_body')),
                  key=lambda block: block['priority'], default=None)
    return tokens_for(preview['text'], calibration) if preview else 0


def without_recalled_notes(content, entries, pending):
    """A shared ID/version is insufficient when the fitted excerpt leaves out part of the note."""
    shown = {item['id']: ' '.join(item['text'].split()) for item in (pending or {}).get('selected', ())
             if item.get('covers_current') and not item.get('not_shown')}
    linked = [content.partition('\n')[0]]
    for key, body, line, pointer in entries:
        if key in shown and all(part.strip() in shown[key] for part in body.split('[…]')):
            continue
        linked.append(line)
    return '\n'.join(linked) if len(linked) > 1 else ''


def fit(blocks, allowance, calibration):
    """Pick blocks in priority order until ``allowance`` tokens are used.

    ``blocks`` is a list of dicts with at least ``id``, ``text``, ``pointer`` and ``priority``
    (lower first). Whole blocks win over partial ones; a block too big for the remaining room is
    offered as complete paragraphs only when at least one whole sentence fits. Otherwise it is
    still represented by its ID and read pointer, so the fact remains reachable without cutting the
    text. Returns ``(selected, dropped)``; ``selected`` keeps the input order of ``blocks``.
    """
    ordered = sorted(enumerate(blocks), key=lambda item: (item[1].get('priority', 0), item[0]))
    remaining = max(0, int(allowance))
    chosen = {}
    dropped = []
    oversize = []
    for index, block in ordered:
        text = block.get('text') or ''
        cost = tokens_for(text, calibration)
        if cost <= remaining:
            chosen[index] = {**block, 'tokens': cost, 'complete': not block.get('partial')}
            remaining -= cost
        else:
            oversize.append((index, block, cost))
    if oversize:
        for index, block, cost in oversize:
            pointer = block.get('pointer') or ''
            if 'preview_body' in block:
                header = _first_line(block['text'])
                snippet = bookends(block['preview_body'], lambda part:
                                   tokens_for('\n'.join((header, part, pointer)), calibration) <= remaining)
                body, pieces = (header + '\n' + snippet if snippet else ''), None
            else:
                body, pieces, _ = partial_text(block.get('text') or '', remaining, calibration, pointer)
            if body:
                text = body + (('\n' + pointer) if pointer else '')
                chosen[index] = {**block, 'text': text, 'tokens': tokens_for(text, calibration),
                                 'complete': False, 'paragraphs': pieces, 'full_tokens': cost}
                break
            pointer_only = not_shown_text(block)
            if pointer_only and tokens_for(pointer_only, calibration) <= remaining:
                chosen[index] = {**block, 'text': pointer_only,
                                 'tokens': tokens_for(pointer_only, calibration),
                                 'complete': False, 'not_shown': True, 'full_tokens': cost}
                remaining = max(0, remaining - chosen[index]['tokens'])
                continue   # a pointer costs few tokens: keep room for later oversized memories
        for index, block, cost in oversize:
            if index in chosen:
                continue
            dropped.append({'id': block.get('id'), 'reason': 'budget', 'tokens': cost})
    selected = [chosen[index] for index in sorted(chosen)]
    return selected, dropped


def assemble(blocks_out, include_opening, *, space, history_tokens, protected_tokens, auxiliary_tokens,
             calibration, read_tools):
    """Render final recall messages, returning measured budget decisions alongside them."""
    from veil import prompts

    recall_head = prompts.text('memory.recall.head')
    opening_head = prompts.text('memory.opening.head')
    recall_empty = prompts.text('memory.recall.empty')
    opening_empty = prompts.text('memory.opening.empty')

    emit_empty = True

    def messages_for(selected):
        recall = [item['text'] for item in selected if item['group'] == 'recall']
        opening = [item['text'] for item in selected if item['group'] == 'opening']
        groups = [(recall_head, recall, recall_empty)]
        if include_opening:
            groups.insert(0, (opening_head, opening, opening_empty))
        return [{'role': 'system', 'content': head + '\n' + ('\n'.join(items) or empty)}
                for head, items, empty in groups if items or emit_empty]

    overhead = tokens_for_messages(messages_for([]), calibration)
    if space is not None and space < protected_tokens + overhead:
        # An empty memory notice must not displace the latest conversation.
        emit_empty = False
        overhead = 0
    if read_tools is None:
        read_tools = {'memory_read': 'memory_read', 'memory_timeline': 'memory_timeline'}
    blocks_out = project_blocks(blocks_out, space, read_tools)
    if space is None:
        selected = [dict(block, tokens=tokens_for(block.get('text') or '', calibration),
                         complete=not block.get('partial')) for block in blocks_out]
        dropped = []
        plan = {'reason': 'unbudgeted'}
        memory_allowance = None
        history_allowance = None
        auxiliary_allowance = None
    else:
        full_messages = messages_for(blocks_out)
        full_need = tokens_for_messages(full_messages, calibration)
        # Reserve empty notices only when they fit alongside the protected exchange.
        # Nonempty messages are measured separately, since they can be cheaper than a notice.
        memory_need = max(0, full_need - overhead)
        plan = split(max(0, space - overhead), history_tokens, memory_need,
                                   protected_tokens, auxiliary_tokens)
        plan['space'] = space
        plan['memory_need'] = memory_need + overhead
        plan['memory'] += overhead
        plan['fixed_overhead'] = overhead
        floor = min(memory_need, max(0, space - overhead - protected_tokens),
                    recall_preview_cost(blocks_out, calibration))
        increase = max(0, overhead + floor - plan['memory'])
        from_history = min(increase, max(0, plan['history'] - protected_tokens))
        plan['history'] -= from_history
        plan['auxiliary'] -= increase - from_history
        memory_allowance = plan['memory'] = plan['memory'] + increase
        fit_allowance = max(0, memory_allowance - overhead)
        if full_need <= memory_allowance:
            selected = [dict(block, tokens=tokens_for(block['text'], calibration),
                             complete=not block.get('partial')) for block in blocks_out]
            dropped = []
        else:
            selected, dropped = fit(blocks_out, fit_allowance, calibration)
        # Measure the real messages and refit until the measured size fits the memory share.
        for _ in range(3):
            messages = messages_for(selected)
            actual = tokens_for_messages(messages, calibration)
            if actual <= memory_allowance:
                break
            fit_allowance = max(0, fit_allowance - (actual - memory_allowance) - 1)
            selected, dropped = fit(blocks_out, fit_allowance, calibration)
        # Last resort: every optional block obeys the same final budget.
        while actual > memory_allowance and selected:
            dropped_item = max(selected, key=lambda item: item.get('priority', 0))
            selected = [item for item in selected if item is not dropped_item]
            dropped = list(dropped) + [{'id': dropped_item['id'], 'reason': 'budget',
                                        'tokens': dropped_item.get('tokens')}]
            messages = messages_for(selected)
            actual = tokens_for_messages(messages, calibration)
        auxiliary_allowance = min(max(0, int(auxiliary_tokens)), plan['auxiliary'],
                                  max(0, space - actual - protected_tokens))
        history_allowance = max(0, int(space) - actual - auxiliary_allowance)
    recall_items = [item for item in selected if item.get('group') == 'recall']
    opening_items = [item for item in selected if item.get('group') == 'opening']
    for item in selected:
        if item.get('event_id'):
            item['story'] = True
    messages = messages_for(selected)
    plan.update(memory_allowance=memory_allowance, memory_used=tokens_for_messages(messages, calibration),
                history_allowance=history_allowance, auxiliary_allowance=auxiliary_allowance)
    return messages, opening_items, recall_items, dropped, plan, emit_empty
