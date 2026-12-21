"""Immutable 20-round chunk compaction for chat turns that rolled out of the active window."""
import hashlib
import json
import logging
import re
import threading
import time

from veil import prompts
from veil.chat.interactions import is_replaced_reply, message_id_for
from veil.core.agent_types import BudgetExceeded, RequestNotSent, identity_text, now, user_name
from veil.core.model_settings import SettingsError, request_config
from veil.life.life_state import local_time_label

CHUNK_LOG, CHUNK_ROUNDS, RETRY_AFTER_SECONDS = 'chat-chunks.jsonl', 20, 60
_CHAT_REF = re.compile(r'\[chat:([^\]\s]+)\]')
_IN_FLIGHT, _LOCK = set(), threading.Lock()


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
    source = [[(r.get('message_id'), r.get('time'), r.get('role'), r.get('content')) for r in g] for g in chunk_groups]
    return f'{conv_key}:{index}:{hashlib.sha256(json.dumps(source, ensure_ascii=False).encode()).hexdigest()[:24]}'


def _time_span(chunk_groups):
    times = [r['time'] for g in chunk_groups for r in g if isinstance(r.get('time'), str) and r['time']]
    if not times:
        return ''
    s, e = local_time_label(times[0]), local_time_label(times[-1])
    return (f'{s}–{e[11:]}' if len(e) >= 16 else s) if s[:10] == e[:10] else f'{s}–{e}'


def _chunk_messages(chat, cfg, chunk_groups, system):
    reader = user_name(chat.cfg)
    lines = [(f"{reader if r.get('role') == 'user' else chat.cfg.name}: "
              f"{f'[chat:{mid}] ' if (mid := message_id_for(r)) else ''}{text}", mid)
             for g in chunk_groups for r in g if (text := ' '.join(str(r.get('content') or '').split()))]
    def fit(sel):
        msgs = [{'role': 'system', 'content': system}, {'role': 'user', 'content': '\n'.join(l for l, _ in sel)}]
        try:
            chat.budget.fit_background(cfg, msgs, 'history_compaction')
            return msgs
        except BudgetExceeded:
            return None
    if not lines:
        return [], set()
    selected, msgs = lines, fit(lines)
    if msgs is None:
        selected = []
        for line in reversed(lines):
            if cand := fit([line, *selected]):
                msgs, selected = cand, [line, *selected]
    return msgs or [], {mid for _, mid in selected if mid}


def _saved_chunks(chat):
    return {r['chunk_id']: r for r in chat.store.read_incremental(f'{chat.cfg.id}/{CHUNK_LOG}')
            if isinstance(r, dict) and isinstance(r.get('chunk_id'), str) and isinstance(r.get('summary'), str)}


def _eligible_chunks(chat, groups=None):
    chunk_count = (getattr(chat, 'history_window', None) or {}).get('dropped_rounds', 0) // CHUNK_ROUNDS
    if not chunk_count:
        return []
    groups = conversation_groups(chat.store.read_incremental(chat.path), chat.session_start) if groups is None else groups
    conv_key, result = f'conversation:{chat.session_start}', []
    for idx in range(chunk_count):
        raw = groups[idx * CHUNK_ROUNDS:(idx + 1) * CHUNK_ROUNDS]
        if len(raw) == CHUNK_ROUNDS:
            vis = [[r for r in g if not r.get('recalled') and not is_replaced_reply(chat, r)] for g in raw]
            if any(vis):
                result.append((idx, _chunk_id(conv_key, idx, vis), vis))
    return result


def _summarize_one(chat, chunk_id, chunk_index, chunk_groups):
    background = getattr(chat, 'background_model', None)
    if not callable(background):
        return None
    record = {'chunk_id': chunk_id, 'conversation': chunk_id.rsplit(':', 2)[0],
              'chunk_index': chunk_index, 'span': _time_span(chunk_groups), 'created_at': now()}
    try:
        cfg = request_config(chat.cfg, 'background', chat.cfg.max_output_tokens)
        msgs, refs = _chunk_messages(chat, cfg, chunk_groups, identity_text(prompts.text('chat.history_compaction'), chat.cfg))
        if not msgs:
            return None
        reply, _, _, _, finish, *_ = chat.budget.request_model(
            cfg, background, msgs, category='history_compaction', accounting='history-compaction', role='background', detail=True)
    except (BudgetExceeded, RequestNotSent, SettingsError):
        return None
    except Exception:
        summary, record['skipped'] = '', 'usage-unknown'
        logging.debug('History chunk compaction failed for %s', chunk_id, exc_info=True)
    else:
        text = reply if isinstance(reply, str) else getattr(reply, 'content', '') or ''
        summary = _CHAT_REF.sub(lambda m: m[0] if m[1] in refs else '',
                                '\n'.join(' '.join(l.split()) for l in text.splitlines() if l.strip())).strip()
        if not summary:
            record['skipped'] = 'unusable-summary'
        elif finish == 'length':
            summary += '\n[Summary ended at the model output limit.]'
    record['summary'] = summary
    chat.store.append(f'{chat.cfg.id}/{CHUNK_LOG}', record)
    return record


def compact_pending_chunks(chat, *, sync=False, eligible=None, saved=None):
    saved = _saved_chunks(chat) if saved is None else saved
    eligible = _eligible_chunks(chat) if eligible is None else eligible
    missing = [(i, cid, grp) for i, cid, grp in eligible if cid not in saved]
    if not missing:
        return []
    if sync:
        return [rec for i, cid, grp in missing if (rec := _summarize_one(chat, cid, i, grp)) and rec['summary']]
    idx, cid, grp = missing[-1]
    key = (str(chat.store.root), chat.cfg.id)
    with _LOCK:
        if key in _IN_FLIGHT or time.monotonic() < getattr(chat, '_compaction_retry_at', 0):
            return []
        _IN_FLIGHT.add(key)
    activity = chat.budget.background_activity(chat.cfg.id)

    def run():
        rec = None
        try:
            with activity:
                rec = _summarize_one(chat, cid, idx, grp)
        except Exception:
            logging.exception('History chunk compaction could not finish for %s', cid)
        finally:
            with _LOCK:
                if not rec:
                    chat._compaction_retry_at = time.monotonic() + RETRY_AFTER_SECONDS
                _IN_FLIGHT.discard(key)

    threading.Thread(target=run, daemon=True, name='veil-history-compact').start()
    return []


def compacted_history_context(chat, *, schedule=True, groups=None):
    if (chat.history_window or {}).get('dropped_rounds', 0) < CHUNK_ROUNDS:
        return []
    saved, eligible = _saved_chunks(chat), _eligible_chunks(chat, groups)
    if schedule and any(cid not in saved for _, cid, _ in eligible):
        compact_pending_chunks(chat, eligible=eligible, saved=saved)
    return [(f"- {rec['span']}: " if rec.get('span') else '- ') + rec['summary'].removeprefix('- ')
            for _, cid, _ in reversed(eligible) if (rec := saved.get(cid)) and rec['summary']]
