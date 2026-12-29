"""Recent experience context, chat cursor reuse for Dream, and legacy draft cleanup.

Daytime background LLM consolidation is retired: the main model records and updates
memories directly during chat/autonomy, and Dream discovers unreviewed chat via chat.jsonl.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta

from veil import prompts
from veil.brain.consolidation_state import load_experience_settings as load_settings, load_state
from veil.brain.content_safety import contains_secret
from veil.brain.learned_evidence import chat_unchanged_since, message_version
from veil.brain.storage.brain_read import BrainRead, aware_record_time
from veil.brain.storage.primitives import (
    REVIEW_LEDGER,
    card_revision,
    json_fingerprint,
    load_json_dict,
)
from veil.core.agent_types import character_chat_text, is_shared_chat_message, message_id_for

__all__ = [
    'BACKFILL', 'COST_CATEGORY', 'ExperienceMemory', 'chat_source_guard', 'chat_source_version',
    'cursor', 'pending_chat', 'erase_experience_drafts', 'load_settings', 'readable_chat_text',
    'stale_chat_drafts', 'verified_versions', 'visible_chat',
]
COST_CATEGORY = 'experience_memory'
BACKFILL = timedelta(days=3)
CONTEXT_HEADING = prompts.text('memory.experience.heading')


def readable_chat_text(row, mid):
    if (is_shared_chat_message(row) and row.get('role') in ('user', 'assistant')
            and not (row.get('virtual_card') or row.get('virtual_card_event'))):
        return character_chat_text(row.get('content'), mid)


def visible_chat(rows, start=0, *, ids=None):
    for index in range(start, len(rows)):
        row = rows[index]
        mid = message_id_for(row)
        # Pre-message_id archives cite the original id, not the later synthetic chat key.
        if ids is not None and not row.get('message_id') and row.get('id') in ids:
            mid = row['id']
        if ids is not None and mid not in ids:
            continue
        content = readable_chat_text(row, mid)
        stamp = aware_record_time(row.get('time'))
        if not isinstance(content, str) or not content.strip() or stamp is None:
            continue
        text = ' '.join(content.split())
        item = {'position': index, 'id': mid, 'time': stamp, 'role': row['role'], 'text': text,
                'version': message_version(row['role'], text, row.get('edited_at')), 'edited_at': row.get('edited_at')}
        if row.get('autonomy_run_id'):
            origin = row.get('autonomy_origin')
            item['own'] = str(origin) if isinstance(origin, str) and origin else True
        yield item


def chat_source_version(versions, ids):
    return json_fingerprint([versions.get(mid) for mid in ids])[:16]


def verified_versions(visible, ids, versions, saved_at):
    if versions:
        if not set(ids).issubset(versions):
            return None
        if any(visible.get(mid, {}).get('version') != v for mid, v in versions.items()):
            return None
        return versions
    if any(not chat_unchanged_since(visible.get(mid), saved_at) for mid in ids):
        return None
    return {mid: visible[mid]['version'] for mid in ids}


def stale_chat_drafts(memory, drafts):
    """After an interrupted chat edit/recall, compare every draft with one snapshot of the chat."""
    visible = None
    for item in drafts:
        *_, draft = item
        source = draft.get('source') or {}
        ids = source.get('message_ids')
        if not ids:
            continue
        if visible is None:
            rows = memory.store.read_incremental(f'{memory.cfg.id}/chat.jsonl')
            visible = {r['id']: r for r in visible_chat(rows)}
        if version := source.get('version'):
            versions = {mid: visible[mid]['version'] for mid in ids if mid in visible}
            if version != chat_source_version(versions, ids):
                yield item
        elif saved := draft.get('saved_at') or draft.get('at'):
            if not verified_versions(visible, ids, None, saved):
                yield item


def chat_source_guard(memory, versions, *, message_ids=(), saved_at=None):
    """Pin a legacy draft's verified inputs on first read, then compare at commit."""
    ids = versions or set(message_ids or ())
    if not ids:
        return None

    def current():
        nonlocal versions
        rows = memory.store.read_incremental(f'{memory.cfg.id}/chat.jsonl')
        live = {r['id']: r for r in visible_chat(rows, ids=ids)}
        verified = verified_versions(live, ids, versions, saved_at)
        if not verified:
            return False
        versions = verified
        return True

    return current


def _has_cursor(event):
    return event.get('kind') in ('checkpoint', 'start')


def cursor(rows, events, now):
    """Reuse legacy experience-memory.jsonl cursor when present; otherwise backfill 3 days."""
    for event in reversed(events):
        if not _has_cursor(event):
            continue
        mid = event.get('through_message_id')
        next_id = event.get('next_message_id')
        pos = event.get('through_position')
        if type(pos) is int and 0 <= pos <= len(rows):
            matches_next = bool(next_id and pos < len(rows) and message_id_for(rows[pos]) == next_id)
            matches_prev = bool(mid and pos > 0 and message_id_for(rows[pos - 1]) == mid)
            if matches_next or matches_prev:
                return pos
        for wanted, advance in ((next_id, 0), (mid, 1)):
            if isinstance(wanted, str):
                for i in range(len(rows) - 1, -1, -1):
                    if message_id_for(rows[i]) == wanted:
                        return i + advance
        if anchors := set(event.get('through_anchors') or []):
            end = min(pos, len(rows)) if type(pos) is int and pos >= 0 else len(rows)
            for i in range(end - 1, -1, -1):
                if message_id_for(rows[i]) in anchors:
                    return i + 1
        if event.get('kind') == 'start':
            if (started := aware_record_time(event.get('time'))) is None:
                return 0
            cutoff = started - BACKFILL
            return next((i for i, r in enumerate(rows) if (s := aware_record_time(r.get('time'))) is None or s >= cutoff), len(rows))
    if any(e.get('kind') == 'checkpoint' for e in events):
        return 0
    cutoff, start = now - BACKFILL, len(rows)
    for i in range(len(rows) - 1, -1, -1):
        if (stamp := aware_record_time(rows[i].get('time'))) is not None and stamp < cutoff:
            break
        start = i
    return start


def erase_experience_drafts(store, role, memory_id):
    """Scrub legacy experience ledgers for an erased memory while leaving unrelated records intact."""
    from veil.paths import atomic_write_bytes

    base = store.root / role
    paths = [base / 'experience-memory-failures.jsonl',
             *base.glob(f'archive/pre-experience-review-*/{REVIEW_LEDGER}'),
             base / REVIEW_LEDGER]
    needle = memory_id.encode('utf-8')
    with store.mutex:
        writes = {}
        for path in paths:
            if not path.is_file():
                continue
            lines, changed = [], False
            for raw in path.read_bytes().splitlines(keepends=True):
                try:
                    row = json.loads(raw)
                except (ValueError, UnicodeError) as exc:
                    if needle in raw:
                        raise ValueError('Damaged experience record may belong to the memory being erased') from exc
                    lines.append(raw)
                    continue
                if not isinstance(row, dict):
                    lines.append(raw)
                    continue
                target = memory_id in (row.get('id'), row.get('memory_id'), row.get('update'))
                updates = {k: '' for k in ('title', 'text', 'draft', 'seen', 'output') if target and row.get(k)}
                items = row.get('items')
                if isinstance(items, list):
                    kept = [it for it in items if not (isinstance(it, dict) and (it.get('id') or row.get('memory_id')) == memory_id)]
                    if len(kept) != len(items):
                        updates['items'] = kept
                if target and not updates.get('items', items) and row.get('kind') in ('deferred-update', 'update-pending-review'):
                    changed = True
                    continue
                if updates:
                    lines.append((json.dumps({**row, **updates}, ensure_ascii=False) + '\n').encode('utf-8'))
                    changed = True
                else:
                    lines.append(raw)
            if changed:
                writes[path] = b''.join(lines)
        for path, data in writes.items():
            atomic_write_bytes(path, data)


def pending_chat(store, role, processed, started_at, *, since=None):
    """Share the same source window and version checks across Dream and its status views."""
    rows = store.read_incremental(f'{role}/chat.jsonl')
    if not rows:
        return [], set()
    start = cursor(rows, store.read_incremental(f'{role}/{REVIEW_LEDGER}'), started_at)
    if since:
        end = len(rows)
        while end > start:
            if (stamp := aware_record_time(rows[end - 1].get('time'))) and stamp < since:
                break
            end -= 1
        start = end
    pending, active = [], set()
    for item in visible_chat(rows, start):
        active.add(item['id'])
        if processed.get(item['id']) != item['version'][:16] and not contains_secret(item['text']):
            pending.append(item)
    return pending, active


class ExperienceMemory:
    """Provides recent active experience context and unreviewed chat discovery for Dream."""

    def __init__(self, cfg, store, budget, memory, settings):
        self.cfg, self.store, self.budget, self.memory, self.settings = cfg, store, budget, memory, settings
        self.switch_path = f'{cfg.id}/experience-memory.json'
        self._lock = threading.Lock()

    def enabled(self):
        state = load_json_dict(self.store.root / self.switch_path)
        return state['enabled'] if state and type(state.get('enabled')) is bool else bool(self.settings['enabled'])

    def set_enabled(self, enabled):
        with self._lock:
            existing = load_json_dict(self.store.root / self.switch_path) or {}
            self.store.replace(self.switch_path, {**existing, 'enabled': bool(enabled)})
            return self.enabled()

    def _now(self):
        clock = getattr(self.budget, 'clock', None)
        return aware_record_time(clock()) if callable(clock) else datetime.now().astimezone()

    def pending_chat(self, processed_chat=None, *, since=None):
        if not self.enabled():
            return [], set()
        state = load_state(self.store.root / self.cfg.id / 'cognitive-consolidation-state.json')
        processed = state['processed_chat'] if processed_chat is None else processed_chat
        return pending_chat(self.store, self.cfg.id, processed, aware_record_time(state['chat_started_at']) or self._now(), since=since)

    def context(self, *, entries=None, read_tool=None, history=()):
        if not self.enabled() or self.memory is None or not self.settings['recent_days']:
            return None
        try:
            from veil.brain.recall.recall_rotation import MEMORY_READ_PAGE_CHARS, bookends
            cutoff = self._now() - timedelta(days=self.settings['recent_days'])
            budget = int(self.settings['recent_chars'])
            with BrainRead(self.memory.brain_authority.db_path) as reader:
                recent = reader.recent_active_memories(cutoff, limit=24)
            lines, used, surfaced = [], 0, {}
            for card in recent:
                mid = card['id']
                if mid in self.memory.replacing_ids or not (text := card['body']):
                    continue
                title = card.get('title') or card.get('name') or ''
                sep = 1 if lines else 0
                remaining = budget - used - sep
                if remaining <= 0:
                    break
                prefix = f'- [memory_id:{mid}] {title}: ' if title else f'- [memory_id:{mid}] '
                body, pointer, truncated = ' '.join(text.split()), '', False
                line = f'{prefix}{body}'
                if len(line) > remaining or (read_tool and len(body) > MEMORY_READ_PAGE_CHARS):
                    entry_cap = min(remaining, max(min(budget, 480), budget // 2))
                    pointer = f' ({read_tool} with memory_id "{mid}")' if read_tool else ''
                    body_limit = min(MEMORY_READ_PAGE_CHARS, entry_cap - len(prefix) - len(pointer)) if read_tool else entry_cap - len(prefix)
                    snippet = (bookends(text, lambda part: len(' '.join(part.split())) <= body_limit)
                               if read_tool else body[:max(0, body_limit - 1)].rstrip() + '…')
                    if body_limit < 0 or not (snippet or pointer):
                        continue
                    body = ' '.join(snippet.split())
                    line = prefix + (body + pointer).strip()
                    truncated = True
                lines.append({'id': mid, 'body': body, 'line': line})
                if not truncated:
                    surfaced[mid] = card_revision(card)
                elif mid not in self.memory.surfaced_versions:
                    surfaced[mid] = ''
                used += sep + len(line)
            # Older chat stays in the original, editable history. Only expose pointers outside the live window.
            if used < budget:
                visible = {row.get('message_id') for row in history}
                for item in reversed(self.pending_chat(since=cutoff)[0]):
                    if item['id'] in visible or item['role'] != 'user':
                        continue
                    ref = 'chat:' + item['id']
                    line = f"- {item['time']:%m-%d %H:%M} [{ref}] (dig_back)"
                    if used + len(line) + 1 > budget:
                        break
                    lines.append({'id': ref, 'body': '', 'line': line})
                    used += len(line) + 1
            lines.reverse()
            if surfaced:
                self.memory.mark_surfaced(surfaced)
            if entries is not None:
                entries.extend(lines)
            return {'role': 'system', 'content': '\n'.join((CONTEXT_HEADING, *(item['line'] for item in lines)))} if lines else None
        except Exception as exc:
            logging.getLogger(__name__).warning('Experience context unavailable (%s)', type(exc).__name__)
            return None

    def status(self, *, processed_chat=None):
        pending_count = None
        try:
            pending, _ = self.pending_chat(processed_chat)
            pending_count = len(pending)
        except Exception as exc:
            logging.getLogger(__name__).warning('Experience pending chat unavailable: %s', type(exc).__name__)
        return {
            'enabled': self.enabled(),
            'available': self.memory is not None and pending_count is not None,
            'pending_chat': pending_count,
            'recent_days': self.settings['recent_days'],
        }
