"""Immutable 20-round chunk compaction for chat turns that rolled out of the active window."""
from contextlib import nullcontext
import hashlib
import json
import logging
import re
import threading
import time
from veil.core.model_settings import request_config, SettingsError

from veil import prompts
from veil.core.agent_types import BudgetExceeded, RequestNotSent, identity_text, now
from veil.core.agent_types import user_name
from veil.life.life_state import local_time_label

CHUNK_LOG = 'chat-chunks.jsonl'
CHUNK_ROUNDS = 20
RETRY_AFTER_SECONDS = 60
_CHAT_REF = re.compile(r'\[chat:([^\]\s]+)\]')

_IN_FLIGHT = set()
_LOCK = threading.Lock()


def conversation_groups(events, start):
    groups = []
    for row in events[start:]:
        role = row['role']
        if role not in ('user', 'assistant') or not isinstance(row['content'], str):
            raise ValueError('invalid chat record')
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


def _chunk_messages(chat, cfg, chunk_groups, system):
    from veil.chat.interactions import message_id_for
    reader = user_name(chat.cfg)
    lines = []
    for group in chunk_groups:
        for row in group:
            who = reader if row.get('role') == 'user' else chat.cfg.name
            mid = message_id_for(row)
            text = ' '.join(str(row.get('content') or '').split())
            if text:
                ref = f'[chat:{mid}] ' if mid else ''
                lines.append((f'{who}: {ref}{text}', mid))
    def fit(selected):
        messages = [{'role': 'system', 'content': system},
                    {'role': 'user', 'content': '\n'.join(line for line, _ in selected)}]
        try:
            chat.budget.fit_background(cfg, messages, 'history_compaction')
        except BudgetExceeded:
            return None
        return messages

    if not lines:
        return [], set()
    selected = lines
    messages = fit(selected)
    if messages is None:
        selected = []
        for line in reversed(lines):
            if candidate := fit([line, *selected]):
                messages = candidate
                selected.insert(0, line)
    return messages or [], {mid for _, mid in selected if mid}


def _saved_chunks(chat):
    saved = {}
    for row in chat.store.read_incremental(f'{chat.cfg.id}/{CHUNK_LOG}'):
        if isinstance(row, dict) and isinstance(row.get('chunk_id'), str) and isinstance(row.get('summary'), str):
            saved[row['chunk_id']] = row
    return saved


def _eligible_chunks(chat, groups=None):
    # recent() determines how many full rounds actually left the rolling window.
    dropped = (getattr(chat, 'history_window', None) or {}).get('dropped_rounds', 0)
    chunk_count = dropped // CHUNK_ROUNDS
    if not chunk_count:
        return []
    if groups is None:
        groups = conversation_groups(chat.store.read(chat.path), chat.session_start)
    conv_key = f'conversation:{chat.session_start}'
    result = []
    for idx in range(chunk_count):
        raw_groups = groups[idx * CHUNK_ROUNDS:(idx + 1) * CHUNK_ROUNDS]
        if len(raw_groups) != CHUNK_ROUNDS:
            continue
        from veil.chat.interactions import is_replaced_reply
        visible = [[row for row in group if not row.get('recalled') and not is_replaced_reply(chat, row)]
                   for group in raw_groups]
        if any(visible):
            result.append((idx, _chunk_id(conv_key, idx, visible), visible))
    return result


def _summarize_one(chat, chunk_id, chunk_index, chunk_groups):
    background = getattr(chat, 'background_model', None)
    if not callable(background):
        return None
    system = identity_text(prompts.text('chat.history_compaction'), chat.cfg)
    record = {
        'chunk_id': chunk_id,
        'conversation': chunk_id.rsplit(':', 2)[0],
        'chunk_index': chunk_index,
        'span': _time_span(chunk_groups),
        'created_at': now(),
    }
    try:
        cfg = request_config(chat.cfg, 'background', chat.cfg.max_output_tokens)
        messages, refs = _chunk_messages(chat, cfg, chunk_groups, system)
        if not messages:
            return None
        reply, _, _, _, finish, *_ = chat.budget.request_model(
            cfg, background, messages, category='history_compaction', accounting='history-compaction',
            role='background', detail=True)
    except (BudgetExceeded, RequestNotSent, SettingsError):
        return None
    except Exception:
        summary = ''
        record['skipped'] = 'usage-unknown'
        logging.debug('History chunk compaction failed for %s', chunk_id, exc_info=True)
    else:
        text = reply if isinstance(reply, str) else getattr(reply, 'content', '') or ''
        summary = '\n'.join(' '.join(line.split()) for line in text.splitlines() if line.strip())
        summary = _CHAT_REF.sub(lambda match: match.group(0) if match[1] in refs else '', summary).strip()
        if not summary:
            record['skipped'] = 'unusable-summary'
        elif finish == 'length':
            summary += '\n[Summary ended at the model output limit.]'
    # A paid attempt that didn't produce a usable summary is terminal for this source revision.
    record['summary'] = summary
    chat.store.append(f'{chat.cfg.id}/{CHUNK_LOG}', record)
    return record


def compact_pending_chunks(chat, *, sync=False, eligible=None, saved=None):
    """Fill an eligible block; no network wait or second chat-log scan in the foreground."""
    saved = _saved_chunks(chat) if saved is None else saved
    eligible = _eligible_chunks(chat) if eligible is None else eligible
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


def compacted_history_context(chat, *, schedule=True, groups=None):
    """Newest-first historical blocks, individually disposable by the context fitter."""
    if (chat.history_window or {}).get('dropped_rounds', 0) < CHUNK_ROUNDS:
        return []
    saved = _saved_chunks(chat)
    eligible = _eligible_chunks(chat, groups)
    if schedule and any(cid not in saved for _, cid, _ in eligible):
        compact_pending_chunks(chat, eligible=eligible, saved=saved)
    return [
        (f"- {rec['span']}: " if rec.get('span') else '- ') + rec['summary'].removeprefix('- ')
        for _, cid, _ in reversed(eligible) if (rec := saved.get(cid)) and rec['summary']
    ]
