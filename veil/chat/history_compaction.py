"""Immutable 20-round chunk compaction for chat turns that rolled out of the active window."""
from contextlib import nullcontext
import hashlib
import json
import logging
import re
import threading
import time
from types import SimpleNamespace

from veil import prompts
from veil.core.agent_types import BudgetExceeded, RequestNotSent, UserError, identity_text, now
from veil.core.character_config import user_name
from veil.life.life_state import local_time_label

CHUNK_LOG = 'chat-chunks.jsonl'
CHUNK_ROUNDS = 20
MAX_ACTIVE_CHUNKS = 5
MAX_CHUNK_INPUT_CHARS = 12000
MAX_SUMMARY_CHARS = 700
SUMMARY_MAX_TOKENS = 280
RETRY_AFTER_SECONDS = 60
_CHAT_REF = re.compile(r'\[chat:([^\]\s]+)\]')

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
        if role not in ('user', 'assistant'):
            continue
        if role == 'user' or not groups:
            groups.append([])
        groups[-1].append(row)
    return groups


def _chunk_id(conv_key, index, chunk_groups):
    # A change to any included message invalidates the old derivative, not just its edges.
    source = [[(row.get('message_id'), row.get('time'), row.get('role'), row.get('content'))
               for row in group] for group in chunk_groups]
    fingerprint = hashlib.sha256(json.dumps(source, ensure_ascii=False).encode()).hexdigest()[:24]
    return f'{conv_key}:{index}:{fingerprint}'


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
    refs = set()
    total = 0
    for group in chunk_groups:
        for row in group:
            who = reader if row.get('role') == 'user' else char
            mid = chat._message_id(row)
            ref = f'[chat:{mid}] ' if isinstance(mid, str) and mid else ''
            text = ' '.join(str(row.get('content') or '').split())
            if not text:
                continue
            line = f'{who}: {ref}{text[:400]}'
            if total + len(line) > MAX_CHUNK_INPUT_CHARS:
                lines.append('…')
                return '\n'.join(lines), refs
            if ref:
                refs.add(mid)
            lines.append(line)
            total += len(line) + 1
    return '\n'.join(lines), refs


def _saved_chunks(chat):
    saved = {}
    for row in chat.store.read_incremental(f'{chat.cfg.id}/{CHUNK_LOG}'):
        if isinstance(row, dict) and isinstance(row.get('chunk_id'), str) and isinstance(row.get('summary'), str):
            saved[row['chunk_id']] = row
    return saved


def _eligible_chunks(chat):
    # recent() already determines the real stepped rolling window (80 -> 61 at turn 81).
    dropped = (getattr(chat, 'history_window', None) or {}).get('dropped_rounds', 0)
    chunk_count = dropped // CHUNK_ROUNDS
    if not chunk_count:
        return []
    groups = _conversation_groups(chat)
    conv_key = f'conversation:{chat.session_start}'
    result = []
    for idx in range(max(0, chunk_count - MAX_ACTIVE_CHUNKS), chunk_count):
        raw_groups = groups[idx * CHUNK_ROUNDS:(idx + 1) * CHUNK_ROUNDS]
        if len(raw_groups) != CHUNK_ROUNDS:
            continue
        visible = [[row for row in group if not row.get('recalled') and not chat.is_replaced_reply(row)]
                   for group in raw_groups]
        if any(visible):
            result.append((idx, _chunk_id(conv_key, idx, visible), visible))
    return result


def _summarize_one(chat, chunk_id, chunk_index, chunk_groups):
    background = getattr(chat, 'background_model', None)
    provider = getattr(chat.cfg, 'background_provider', None)
    if not callable(background) or not provider or provider.get('missing'):
        return None
    model_fn = getattr(background, '__dict__', {}).get('raw') or background
    transcript, refs = _format_chunk_input(chat, chunk_groups)
    if not transcript:
        return None
    system = identity_text(prompts.text('chat.history_compaction'), chat.cfg)
    messages = [{'role': 'system', 'content': system}, {'role': 'user', 'content': transcript}]
    request_cfg = SimpleNamespace(id=chat.cfg.id, provider=provider,
                                  max_output_tokens=SUMMARY_MAX_TOKENS)
    try:
        reservation = chat.budget.reserve(request_cfg, messages=messages)[0]
    except (BudgetExceeded, UserError):
        return None
    try:
        chat.budget.mark_dispatched(reservation)
    except Exception:
        chat.budget.release_not_sent(reservation)
        raise
    record = {
        'chunk_id': chunk_id,
        'conversation': chunk_id.rsplit(':', 2)[0],
        'chunk_index': chunk_index,
        'span': _time_span(chunk_groups),
        'created_at': now(),
    }
    try:
        reply, input_tok, output_tok, cached_tok, finish, *_ = model_fn(
            messages, max_tokens=SUMMARY_MAX_TOKENS, detail=True)
        chat.budget.settle(reservation, request_cfg, input_tok, output_tok, cached_tok,
                           tolerate_over_bound=True)
    except Exception as exc:
        if isinstance(exc, RequestNotSent) or getattr(exc, 'not_sent', False):
            chat.budget.release_not_sent(reservation)
            return None
        chat.budget.settle_upper_bound(reservation, accounting='history-compaction-usage-unknown')
        summary = ''
        record['skipped'] = 'usage-unknown'
        logging.debug('History chunk compaction failed for %s', chunk_id, exc_info=True)
    else:
        text = reply if isinstance(reply, str) else getattr(reply, 'content', '') or ''
        summary = '\n'.join(' '.join(line.split()) for line in text.splitlines() if line.strip())
        summary = _CHAT_REF.sub(lambda match: match.group(0) if match[1] in refs else '', summary).strip()
        if not summary or len(summary) > MAX_SUMMARY_CHARS or finish == 'length':
            summary = ''
            record['skipped'] = 'unusable-summary'
    # A paid attempt that didn't produce a usable summary is terminal for this source revision.
    record['summary'] = summary
    chat.store.append(f'{chat.cfg.id}/{CHUNK_LOG}', record)
    return record


def compact_pending_chunks(chat, *, sync=False, eligible=None, saved=None):
    """Fill an eligible block; no network wait or second chat-log scan in the foreground."""
    eligible = _eligible_chunks(chat) if eligible is None else eligible
    if not eligible:
        return []
    saved = _saved_chunks(chat) if saved is None else saved
    missing = [(idx, cid, grp) for idx, cid, grp in eligible if cid not in saved]
    if not missing:
        return []
    if sync:
        return [rec for idx, cid, grp in missing
                if (rec := _summarize_one(chat, cid, idx, grp)) and rec['summary']]
    idx, cid, grp = missing[-1]
    key = (str(chat.store.root), chat.cfg.id)
    with _LOCK:
        if key in _IN_FLIGHT or time.monotonic() < getattr(chat, '_compaction_retry_at', 0):
            return []
        _IN_FLIGHT.add(key)

    budget = chat.budget
    character = getattr(budget.local, 'autonomy', None)
    category = getattr(budget.local, 'category', None) or ('autonomy' if character else 'chat')
    activity_scope = {'autonomy': budget.autonomous, 'glance': budget.glancing}.get(category)

    def run():
        record = None
        try:
            # A worker inherits the activity cap, not a temporary grant scoped to the triggering run.
            with activity_scope(character or chat.cfg.id) if activity_scope else nullcontext():
                record = _summarize_one(chat, cid, idx, grp)
        except Exception:
            logging.exception('History chunk compaction could not finish for %s', cid)
        finally:
            with _LOCK:
                if not record:
                    chat._compaction_retry_at = time.monotonic() + RETRY_AFTER_SECONDS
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
        compact_pending_chunks(chat, eligible=eligible, saved=saved)
    lines = []
    for _, cid, _ in eligible:
        rec = saved.get(cid)
        if not rec or not rec['summary']:
            continue
        span = rec.get('span') or ''
        prefix = f'- {span}: ' if span else '- '
        lines.append(prefix + rec['summary'].removeprefix('- '))
    if not lines:
        return ''
    return 'Earlier chat summaries (historical reference only; use search_chat_history for exact quotes):\n' + '\n'.join(lines)
