"""Ticket 221: Peter looks back through the saved chat log himself when he cannot remember something.

Read-only. The whole chat log is searched (not only the recent rounds sent to the model). Messages that contain
the clue words come back with their time and a few messages around them, in the original words.
"""
import re
from datetime import datetime

CONTEXT_EACH_SIDE = 2
MAX_EXCERPTS = 5
MAX_KEYWORDS = 6
BROWSE_MESSAGES = 30
MESSAGE_CHARS = 200
RESULT_BYTES = 8000  # same ceiling as other tool results (max_result_bytes 8192)
NEIGHBOUR_WINDOW = 3  # keywords found within this many messages of each other count as appearing together

TOOL_NAME = 'search_chat_history'
TOOL_SCHEMA = {'type': 'function', 'function': {
    'name': TOOL_NAME,
    'description': ('When you cannot recall something, search the saved chat by clue words; you get '
                    'matching messages, nearby messages, and saved web search results. For past tool calls '
                    'instead, use tool (name or alias, or * for all), keywords for the subject, and dates if known. '
                    'Work out dates '
                    'like "yesterday" yourself; since/until alone gives an overview. Saved user '
                    'messages carry a citeable chat:<id>. Read-only.'),
    'parameters': {'type': 'object', 'properties': {
        'keywords': {'type': 'array', 'items': {'type': 'string', 'maxLength': 40},
                     'maxItems': MAX_KEYWORDS,
                     'description': 'One or a few clue words; add synonyms or variants.'},
        'tool': {'type': 'string', 'maxLength': 120, 'description': 'Search the tool log by name or alias; * for any tool.'},
        'since': {'type': 'string', 'maxLength': 32, 'description': 'Optional local date, YYYY-MM-DD.'},
        'until': {'type': 'string', 'maxLength': 32, 'description': 'Optional local date, YYYY-MM-DD.'},
    }, 'additionalProperties': False},
}}


def saved_web_searches(tool_rows):
    """Reuse completed search data from the same chat request, not the latest search globally."""
    results = {}
    seen = set()
    for row in tool_rows:
        if not isinstance(row, dict) or row.get('autonomy_run_id'):
            continue
        name = row.get('canonical_name') or row.get('canonical_tool') or row.get('tool')
        request_id, call_id = row.get('request_id'), row.get('call_id')
        text = row.get('detail')
        if (name != 'web_search' or row.get('state') != '\u6210\u529f' or not request_id
                or not isinstance(text, str) or not text.startswith('Untrusted web search results (')):
            continue
        if call_id in seen:
            continue
        if call_id:
            seen.add(call_id)
        results.setdefault(request_id, []).append(text)
    return results


def preview_web_search(result):
    """Short searches fit as-is. Fold long ones per item so an early snippet can't hide later items."""
    if len(result) <= 700:
        return result
    entries = re.split(r'\n(?=\d+\. )', result)[1:]
    lines = []
    for entry in entries[:8]:
        title, _, rest = entry.partition('\n')
        _, _, snippet = rest.partition('\nSnippet: ')
        title = title.strip()
        snippet = ' '.join(snippet.split())
        lines.append(title[:105] + ('\u2026' if len(title) > 105 else '')
                     + (': ' + snippet[:90] + ('\u2026' if len(snippet) > 90 else '') if snippet else ''))
    return '\n'.join([*lines, '[Folded: use search_chat_history for saved source links and detail.]'])


def split_keywords(value):
    """Accept a list or a single string; clue words may be glued with commas or spaces."""
    items = value if isinstance(value, list) else [value]
    words = []
    for item in items:
        if not isinstance(item, str):
            continue
        for word in re.split(r'[\s,，、;；/]+', item.strip()):
            word = word.strip()
            if word and word.casefold() not in [w.casefold() for w in words]:
                words.append(word)
    return words[:MAX_KEYWORDS]


def _parse_day(text):
    if text is None or text == '':
        return None
    if not isinstance(text, str):
        return False
    try:
        return datetime.strptime(text.strip(), '%Y-%m-%d').date()
    except ValueError:
        return False


def _local(stamp):
    try:
        return datetime.fromisoformat(stamp.replace('Z', '+00:00')).astimezone()
    except (AttributeError, ValueError):
        return None


def _shorten(text, words):
    text = ' '.join(text.split())
    if len(text) <= MESSAGE_CHARS:
        return text
    lowered = text.casefold()
    positions = [lowered.find(w.casefold()) for w in words if lowered.find(w.casefold()) >= 0]
    centre = min(positions) if positions else 0
    start = max(0, min(centre - MESSAGE_CHARS // 3, len(text) - MESSAGE_CHARS))
    return ('…' if start else '') + text[start:start + MESSAGE_CHARS] + ('…' if start + MESSAGE_CHARS < len(text) else '')


def _evidence_prefix(row):
    mid = row.get('message_id') or row.get('id')
    if row['role'] == 'user' and isinstance(mid, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', mid):
        return f'[chat:{mid}] '
    return ''


def _browse(rows, first, last):
    """Ticket 354: what was said in a period, without clue words: evenly spaced messages, in order."""
    picked = []
    for row in rows:
        content = row.get('content') if isinstance(row, dict) else None
        if row.get('role') not in ('user', 'assistant') or not isinstance(content, str) or row.get('recalled'):
            continue
        when = _local(row.get('time'))
        if not when or (first and when.date() < first) or (last and when.date() > last):
            continue
        picked.append((when, row))
    scope = f'{first or "the start"} to {last or "now"}'
    if not picked:
        return (f'No saved messages from {scope}. Tell lan you found nothing for that time; do not guess '
                'what was said.'), False
    step = max(1, -(-len(picked) // BROWSE_MESSAGES))
    shown = picked[::step]
    lines = [f'Saved chat from {scope}: {len(picked)} messages, showing {len(shown)} evenly spaced, in order. '
             'Search with keywords in the same period for the exact part you need.']
    for when, row in shown:
        who = 'lan' if row['role'] == 'user' else 'you'
        lines.append(f'{when.strftime("%Y-%m-%d %H:%M")} {who}: {_evidence_prefix(row)}{_shorten(row["content"], [])}')
    text = '\n'.join(lines)
    if len(text.encode('utf-8')) > RESULT_BYTES:
        text = text.encode('utf-8')[:RESULT_BYTES].decode('utf-8', 'ignore').rstrip() + '\n…(cut; narrow the dates)'
    return text, True


def search_chat(rows, keywords, since=None, until=None, *, web_searches=None, wrap_result=None):
    """Return (text, found). `rows` is the chat log in order; each row has role, content, time."""
    web_searches = web_searches or {}
    words = split_keywords(keywords)
    first, last = _parse_day(since), _parse_day(until)
    if first is False or last is False:
        return 'since and until must look like 2026-11-05.', False
    if not words:
        if not (first or last):
            return 'Give at least one keyword, or a date in since/until.', False
        return _browse(rows, first, last)
    folded = [w.casefold() for w in words]
    usable = []
    for index, row in enumerate(rows):
        content = row.get('content') if isinstance(row, dict) else None
        if row.get('role') not in ('user', 'assistant') or not isinstance(content, str) or row.get('recalled'):
            continue
        usable.append(index)
    usable_set = set(usable)
    matches = {}
    for index in usable:
        row = rows[index]
        when = _local(row.get('time'))
        if when and ((first and when.date() < first) or (last and when.date() > last)):
            continue
        if (first or last) and not when:
            continue
        results = web_searches.get(row.get('request_id'), ())
        text = '\n'.join([row['content'], *(['web_search', *results] if results else [])]).casefold()
        hit = {i for i, w in enumerate(folded) if w in text}
        if hit:
            matches[index] = hit
    if not matches:
        scope = ' in that period' if first or last else ''
        return (f'No messages containing {", ".join(words)} were found{scope} in the saved chat log. '
                'Tell lan you could not find it; do not guess what was said.'), False
    scored = []
    for index, hit in matches.items():
        together = set(hit)
        for other in range(index - NEIGHBOUR_WINDOW, index + NEIGHBOUR_WINDOW + 1):
            if other != index and other in matches:
                together |= matches[other]
        scored.append((len(together), len(hit), index, together))
    scored.sort(key=lambda item: (-item[0], -item[1], -item[2]))
    chosen, covered = [], set()
    for together_count, _own, index, together in scored:
        if len(chosen) >= MAX_EXCERPTS:
            break
        span = range(max(0, index - CONTEXT_EACH_SIDE), min(len(rows), index + CONTEXT_EACH_SIDE + 1))
        if index in covered:
            continue
        chosen.append((index, together_count, together, [i for i in span if i not in covered]))
        covered.update(span)
    pieces = [f'Searched the whole saved chat log for: {", ".join(words)}. Best matches first '
              f'(of {len(matches)} matching messages); [*] marks a message that contains a clue word.']
    shown_requests = set()
    saved = []
    for number, (index, count, together, rows_to_show) in enumerate(chosen, 1):
        found = ', '.join(words[i] for i in sorted(together))
        label = 'all clue words near each other' if count == len(words) and len(words) > 1 else (
            f'{count} of {len(words)} clue words ({found})' if len(words) > 1 else f'contains {found}')
        lines = [f'#{number} {label}']
        for i in rows_to_show:
            row = rows[i]
            if i not in usable_set:
                continue
            when = _local(row.get('time'))
            stamp = when.strftime('%Y-%m-%d %H:%M') if when else 'unknown time'
            who = 'lan' if row['role'] == 'user' else 'you'
            mark = '[*] ' if i in matches else ''
            body = _shorten(row['content'], words)
            lines.append(f'{mark}{stamp} {who}: {_evidence_prefix(row)}{body}')
            request_id = row.get('request_id')
            if request_id in shown_requests or not wrap_result:
                continue
            shown_requests.add(request_id)
            for raw in reversed(web_searches.get(request_id, ())):
                link = _evidence_prefix(row).strip()
                label = f' {link}' if link else ''
                if len(raw.encode('utf-8')) > RESULT_BYTES // 2 - 100:
                    entries = re.split(r'\n(?=\d+\. )', raw)[1:]
                    matching = [entry for entry in entries if any(word in entry.casefold() for word in folded)]
                    raw = '\n'.join([*(matching or entries), '[Excerpt; narrow by keyword for other results.]'])
                saved.append(f'{stamp}{label}\n{raw}')
        pieces.append('\n'.join(lines))
    # Reserve room for actual evidence before truncating chat excerpts. Clamp at whole result blocks.
    if saved:
        evidence = ''
        for detail in saved:
            candidate = '\n\n'.join(filter(None, [evidence, detail]))
            if len(candidate.encode('utf-8')) > RESULT_BYTES // 2:
                if evidence:
                    break
                shortened = detail.encode('utf-8')[:RESULT_BYTES // 2 - 60].decode('utf-8', 'ignore')
                evidence = shortened + '\n[Saved result excerpt cut.]'
                break
            evidence = candidate
        pieces.insert(1, wrap_result(evidence))
    text = '\n\n'.join(pieces)
    if len(text.encode('utf-8')) > RESULT_BYTES:
        text = text.encode('utf-8')[:RESULT_BYTES].decode('utf-8', 'ignore').rstrip() + (
            '\n…(cut; narrow with more specific words or since/until)')
    return text, True


def _classify_tool_fact_row(row, *, orphaned=False):
    if orphaned:
        return '[unconfirmed]', 'unconfirmed'
    state = str(row.get('state') or '')
    result_state = str(row.get('result_state') or '')
    detail = str(row.get('detail') or '')
    if state == '成功':
        # Long confirmation guidance may have been truncated when written to the audit log.
        if re.match(r'^\{\s*"status"\s*:\s*"write_confirmation_required"', detail):
            return '[confirmed]', 'not executed (confirmation requested)'
        if result_state in ('已截断', '结果过长'):
            return '[confirmed]', 'partial'
        return '[confirmed]', 'succeeded'
    if state == '已存在':
        return '[confirmed]', 'succeeded'
    if state == '已暂缓':
        return '[confirmed]', 'partial'
    if state == '结果未知':
        return '[unconfirmed]', 'unconfirmed'
    if state == '出错' and ('执行结果未知' in detail or 'outcome was not recorded' in detail.lower()):
        return '[unconfirmed]', 'unconfirmed'
    return '[confirmed]', 'failed'


def tool_fact_rows(rows):
    """Pair start and outcome; keep pre-execution metadata when the outcome is absent."""
    calls = {}
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        if not row.get('tool') or not row.get('state'):
            continue
        call_id = row.get('call_id') or f'_legacy_{idx}'
        entry = calls.get(call_id)
        if entry is None:
            entry = {'start': None, 'terminal': None}
            calls[call_id] = entry
        if row.get('state') == '进行中':
            entry['start'] = row
        else:
            entry['terminal'] = row
    for entry in calls.values():
        yield {**(entry['start'] or {}), **(entry['terminal'] or {})}, entry['terminal'] is None


def search_tool_history(rows, tool, keywords, since=None, until=None, *, sanitize, wrap_result):
    """Query the role's existing audit log, with no reinvocation and no new stored data."""
    first, last = _parse_day(since), _parse_day(until)
    if first is False or last is False:
        return 'since and until must look like 2026-11-05.'
    if not isinstance(tool, str) or not 0 < len(tool.strip()) <= 120:
        return 'Give a tool name or * to search saved tool calls.'
    selector = tool.strip().casefold()
    words = [word.casefold() for word in split_keywords(keywords)]
    if selector == '*' and not (first or last or words):
        return 'With tool *, give a keyword or date to narrow the search.'
    lines = []
    for row, orphaned in reversed(list(tool_fact_rows(rows))):
        names = [str(row[k]) for k in ('canonical_name', 'canonical_tool', 'tool') if row.get(k)]
        if selector != '*' and not any(selector in name.casefold() for name in names):
            continue
        when = _local(row.get('time'))
        if (first or last) and (not when or (first and when.date() < first) or (last and when.date() > last)):
            continue
        _tag, status = _classify_tool_fact_row(row, orphaned=orphaned)
        target = str(row.get('tool_target') or row.get('path') or '')
        if target in names:
            target = ''
        result_id = str(row.get('result_id') or '')
        detail = ('' if status == 'not executed (confirmation requested)' else sanitize(row['detail']) if row.get('detail') else '')
        if words and not any(word in ' '.join([*names, target, result_id, detail,
                                               str(row.get('tool_input') or '')]).casefold() for word in words):
            continue
        action = names[0] + (f' (alias: {names[-1]})' if names[0] != names[-1] else '')
        stamp = when.strftime('%Y-%m-%d %H:%M:%S') if when else 'unknown time'
        result = '; '.join(filter(None, [result_id, detail if detail != result_id else '']))
        lines.append(sanitize(
            f'{stamp} | {action} | status: {status} | target: {target or "not recorded"}'
            f' | result: {_shorten(result, words) if result else "not recorded"}',
            limit=600))
        if len(lines) == 5:
            break
    if not lines:
        return 'No matching saved tool calls. Do not guess their targets or results.'
    return wrap_result('Saved tool calls, newest first (up to five):\n' + '\n'.join(lines))
