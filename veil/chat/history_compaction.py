"""Immutable 20-round chunk compaction for chat turns that rolled out of the active window."""
import logging
import threading
from types import SimpleNamespace

from veil import prompts
from veil.core.agent_types import BudgetExceeded, UserError, identity_text, now
from veil.core.character_config import user_name
from veil.life.life_state import local_time_label

CHUNK_LOG = 'chat-chunks.jsonl'
CHUNK_ROUNDS = 20
MAX_ACTIVE_CHUNKS = 5
MAX_CHUNK_INPUT_CHARS = 12000
MAX_SUMMARY_CHARS = 700
SUMMARY_MAX_TOKENS = 280

_IN_FLIGHT = set()
_LOCK = threading.Lock()


def _conversation_groups(chat):
    events = chat.store.read(chat.path)
    start = getattr(chat, 'session_start', 0)
    groups = []
    for row in events[start:]:
        if not isinstance(row, dict):
            continue
        role = row.get('role')
        if role not in ('user', 'assistant') or row.get('recalled') or chat.is_replaced_reply(row):
            continue
        if role == 'user' or not groups:
            groups.append([])
        groups[-1].append(row)
    return groups


def _chunk_id(conv_key, index, chunk_groups):
    first = chunk_groups[0][0].get('message_id') or chunk_groups[0][0].get('time') or ''
    last = chunk_groups[-1][-1].get('message_id') or chunk_groups[-1][-1].get('time') or ''
    return f'{conv_key}:{index}:{first}:{last}'


def _time_span(chunk_groups):
    times = [row.get('time') for group in chunk_groups for row in group if isinstance(row.get('time'), str) and row.get('time')]
    if not times:
        return ''
    start_label, end_label = local_time_label(times[0]), local_time_label(times[-1])
    if start_label[:10] == end_label[:10]:
        return f'{start_label}–{end_label[11:]}' if len(end_label) >= 16 else start_label
    return f'{start_label}–{end_label}'


def _format_chunk_input(chat, chunk_groups):
    reader = user_name(chat.cfg)
    char = chat.cfg.name
    lines = []
    total = 0
    for group in chunk_groups:
        for row in group:
            who = reader if row.get('role') == 'user' else char
            mid = row.get('message_id')
            ref = f'[chat:{mid}] ' if row.get('role') == 'user' and isinstance(mid, str) and mid else ''
            text = ' '.join(str(row.get('content') or '').split())
            if not text:
                continue
            line = f'{who}: {ref}{text[:400]}'
            if total + len(line) > MAX_CHUNK_INPUT_CHARS:
                lines.append('…')
                return '\n'.join(lines)
            lines.append(line)
            total += len(line) + 1
    return '\n'.join(lines)


def _saved_chunks(chat):
    saved = {}
    for row in chat.store.read_incremental(f'{chat.cfg.id}/{CHUNK_LOG}'):
        if isinstance(row, dict) and isinstance(row.get('chunk_id'), str) and isinstance(row.get('summary'), str):
            saved[row['chunk_id']] = row
    return saved


def _eligible_chunks(chat):
    groups = _conversation_groups(chat)
    keep = min(len(groups), max(1, int(getattr(chat.cfg, 'history_rounds', 80) or 80)))
    dropped = max(0, len(groups) - keep)
    chunk_count = dropped // CHUNK_ROUNDS
    if chunk_count <= 0:
        return []
    conv_key = chat._conversation_key()
    start_index = max(0, chunk_count - MAX_ACTIVE_CHUNKS)
    result = []
    for idx in range(start_index, chunk_count):
        slice_groups = groups[idx * CHUNK_ROUNDS:(idx + 1) * CHUNK_ROUNDS]
        result.append((idx, _chunk_id(conv_key, idx, slice_groups), slice_groups))
    return result


def _summarize_one(chat, chunk_id, chunk_index, chunk_groups):
    bg = getattr(chat, 'background_model', None)
    model_fn = getattr(bg, '__dict__', {}).get('raw') or bg if bg is not None else chat.model
    provider = (getattr(chat.cfg, 'background_provider', None) or chat.cfg.provider) if bg is not None else chat.cfg.provider
    if model_fn is None or not isinstance(provider, dict) or provider.get('missing'):
        return None
    transcript = _format_chunk_input(chat, chunk_groups)
    if not transcript.strip():
        return None
    system = identity_text(prompts.text('chat.history_compaction'), chat.cfg)
    messages = [
        {'role': 'system', 'content': system},
        {'role': 'user', 'content': transcript},
    ]
    request_cfg = SimpleNamespace(
        id=chat.cfg.id, provider=provider, max_output_tokens=SUMMARY_MAX_TOKENS,
    )
    try:
        reservation = chat.budget.reserve(request_cfg, messages=messages)[0]
    except (BudgetExceeded, UserError):
        return None
    try:
        response = model_fn(messages, max_tokens=SUMMARY_MAX_TOKENS)
    except Exception:
        try:
            chat.budget.release_not_sent(reservation)
        except Exception:
            pass
        logging.debug('History chunk compaction skipped for %s', chunk_id, exc_info=True)
        return None
    reply, prompt_tok, completion_tok, cached_tok, *_ = response
    text = reply if isinstance(reply, str) else getattr(reply, 'content', '') or ''
    summary = ' '.join(str(text).split()).strip()[:MAX_SUMMARY_CHARS]
    try:
        chat.budget.settle(reservation, request_cfg, prompt_tok, completion_tok, cached_tok)
    except Exception:
        pass
    if not summary:
        return None
    record = {
        'chunk_id': chunk_id,
        'conversation': chat._conversation_key(),
        'chunk_index': chunk_index,
        'span': _time_span(chunk_groups),
        'summary': summary,
        'created_at': now(),
    }
    chat.store.append(f'{chat.cfg.id}/{CHUNK_LOG}', record)
    return record


def compact_pending_chunks(chat, *, sync=False):
    """Summarize the newest missing rolled-out 20-round chunk without blocking chat."""
    eligible = _eligible_chunks(chat)
    if not eligible:
        return []
    saved = _saved_chunks(chat)
    missing = [(idx, cid, grp) for idx, cid, grp in eligible if cid not in saved]
    if not missing:
        return []
    if sync:
        created = []
        for idx, cid, grp in missing:
            rec = _summarize_one(chat, cid, idx, grp)
            if rec:
                created.append(rec)
        return created
    # Background mode: schedule at most one missing chunk at a time to stay light.
    idx, cid, grp = missing[-1]
    key = (chat.cfg.id, cid)
    with _LOCK:
        if key in _IN_FLIGHT:
            return []
        _IN_FLIGHT.add(key)

    def run():
        try:
            _summarize_one(chat, cid, idx, grp)
        finally:
            with _LOCK:
                _IN_FLIGHT.discard(key)

    threading.Thread(target=run, daemon=True, name='veil-history-compact').start()
    return []


def compacted_history_context(chat, *, schedule=True):
    """Return bounded summaries of rolled-out 20-round chunks for the volatile tail."""
    eligible = _eligible_chunks(chat)
    if not eligible:
        return ''
    saved = _saved_chunks(chat)
    if schedule and any(cid not in saved for _, cid, _ in eligible):
        compact_pending_chunks(chat, sync=False)
    lines = []
    for _, cid, _ in eligible:
        rec = saved.get(cid)
        if not rec:
            continue
        span = rec.get('span') or ''
        prefix = f'- {span}: ' if span else '- '
        lines.append(prefix + rec['summary'])
    if not lines:
        return ''
    return 'Earlier chat summaries (use search_chat_history for exact quotes):\n' + '\n'.join(lines)
