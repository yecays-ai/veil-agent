"""Select visible chat and track its evidence, drafts and recovery receipts."""
import json
from datetime import timedelta

from veil import prompts
from veil.brain.event_story import preview
from veil.brain.learned_evidence import chat_unchanged_since
from veil.brain.storage.primitives import (
    FAILURE_LEDGER,
    REVIEW_ARCHIVE_PREFIX,
    REVIEW_LEDGER,
    aware_record_time,
    json_fingerprint,
    legacy_failure_ref,
    narrative_parts,
    review_slots,
    sha256_hex,
)
from veil.core.agent_types import (
    UserError,
    character_chat_text,
    character_name,
    is_shared_chat_message,
    message_id_for,
    user_name,
)
from veil.core.facts import native_token_limits

BACKFILL = timedelta(days=3)
MESSAGE_CHARS = 1500
REQUEST_CHARS = 12000
MAX_OUTPUT_TOKENS = 8000
MAX_ENTRIES = 2


def readable_chat_text(row, mid):
    if (is_shared_chat_message(row) and row.get('role') in ('user', 'assistant')
            and not (row.get('virtual_card') or row.get('virtual_card_event'))):
        return character_chat_text(row.get('content'), mid)


def visible_chat(rows, start=0, *, ids=None):
    for index in range(start, len(rows)):
        row = rows[index]
        mid = message_id_for(row)
        if ids is not None and mid not in ids:
            continue
        content = readable_chat_text(row, mid)
        stamp = aware_record_time(row.get('time'))
        if not isinstance(content, str) or not content.strip() or stamp is None:
            continue
        text = ' '.join(content.split())
        version = row['role'] + '\n' + text
        if row.get('edited_at'):
            version += '\n' + row['edited_at']
        item = {'position': index, 'id': mid, 'time': stamp, 'role': row['role'], 'text': text,
                'version': sha256_hex(version), 'edited_at': row.get('edited_at')}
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
    """After an interrupted edit, compare every draft with one snapshot of the chat."""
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


def has_cursor(event):
    return event.get('kind') in ('checkpoint', 'start')


def cursor(rows, events, now):
    for event in reversed(events):
        if not has_cursor(event):
            continue
        mid = event.get('through_message_id')
        next_id = event.get('next_message_id')
        pos = event.get('through_position')
        if type(pos) is int and 0 <= pos <= len(rows):
            # Trust the saved index only when the surrounding message IDs still match (guards against edits/deletes).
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


def pending(rows, events, start):
    progress, out = chunk_progress(events), []
    for item in visible_chat(rows, start):
        parts = narrative_parts(item['text'], MESSAGE_CHARS)
        chunks = [{**item, 'text': part, 'chunk': i, 'chunks': len(parts)} for i, part in enumerate(parts)]
        if (progress and progress.get('message_id') == item['id']
                and progress.get('version', item['version']) == item['version']):
            chunks = chunks[max(0, int(progress.get('next_chunk') or 0)):]
            if chunks and 0 < (offset := int(progress.get('offset') or 0)) < len(chunks[0]['text']):
                chunks[0] = dict(chunks[0], text=chunks[0]['text'][offset:], offset=offset)
        out.extend(chunks)
    return out


def chunk_progress(events):
    for event in reversed(events):
        if event.get('kind') == 'chunk-progress':
            return event
        if has_cursor(event):
            return event.get('progress')
    return None


def batch_resume(events):
    return next((e for e in reversed(events)
                 if has_cursor(e) or 'next_batch_limit' in e), {})


def next_batch(pending, resume, cap):
    if (end := resume.get('retry_through')) and not any(item['id'] == end for item in pending):
        resume = {}
    continuation = resume.get('next_batch_limit')
    char_limit = min(resume.get('next_batch_chars', REQUEST_CHARS),
                     max(1, REQUEST_CHARS * cap // MAX_OUTPUT_TOKENS))
    limit = min(continuation or len(pending), max(1, cap // 64))
    batch, used = [], 0
    for item in pending[:limit]:
        if used + len(item['text']) > char_limit:
            if not batch:
                # Keep the original chunk index; its partial progress is a character offset.
                batch.append(dict(item, text=item['text'][:char_limit], partial=True))
            break
        batch.append(dict(item))
        used += len(item['text'])
    return batch


def _fit_candidates(candidates, fits):
    fitted = []
    for item in candidates:
        if not fits(fitted + [item]):
            body = item['text']
            item = dict(item, whole=False, text_truncated=True)
            low, high = 0, len(body)
            while low < high:
                mid = (low + high + 1) // 2
                item['text'] = preview(body, mid)
                if fits(fitted + [item]):
                    low = mid
                else:
                    high = mid - 1
            item['text'] = preview(body, low)
            if not item['text']:
                break
        fitted.append(item)
    return fitted


def _message(row, number, user, name):
    item = {'n': number, 'time': row['time'].strftime('%Y-%m-%d %H:%M'),
            'from': user if row['role'] == 'user' else name, 'text': row['text']}
    if own := row.get('own'):
        item['sent_on_your_own'] = 'after: ' + own if isinstance(own, str) else 'during one of your autonomous wakes'
    return item


def prepare_request(pending, resume, *, cfg, budget, now, load_earlier):
    """Fit the chat first. Only search earlier memories for the slice that will actually be sent."""
    cap = min(MAX_OUTPUT_TOKENS, cfg.max_output_tokens)
    batch = next_batch(pending, resume, cap)
    first_day, user = batch[0]['time'], user_name(cfg)
    prompt = prompts.text('memory.experience.prompt').format(
        entry_chars=0, update_chars=0, max_entries=MAX_ENTRIES, user_name=user, character_name=character_name(cfg),
        example_date=f'{first_day.strftime("%b")} {first_day.day} or {first_day.month}月{first_day.day}日')

    now = now.astimezone(first_day.tzinfo).strftime('%Y-%m-%d %H:%M')

    def build(messages, cands=()):
        earlier = [c if c['whole'] else dict(c, too_long_to_rewrite=True) for c in cands]
        data = {'local_time_now': now, 'earlier_entries': earlier, 'messages': messages}
        return [{'role': 'system', 'content': cfg.persona}, {'role': 'system', 'content': prompt},
                {'role': 'user', 'content': json.dumps(data, ensure_ascii=False, separators=(',', ':'))}]

    max_input = cfg.provider['max_input_tokens']
    _, window = native_token_limits(cfg.provider)
    window = window or max_input
    overhead = budget.input_tokens(cfg, build([]))
    space = min(max_input, window - min(cap, max(1, (window - overhead) // 2)))

    while True:
        messages = [_message(row, n, user, cfg.name) for n, row in enumerate(batch, 1)]
        if budget.input_tokens(cfg, build(messages)) <= space:
            break
        if len(batch) > 1:
            batch = batch[:len(batch) // 2]
            continue
        first = batch[0]
        if len(first['text']) <= 1:
            raise UserError('经历整理的模型上下文放不下提示和一条消息，聊天记录已保留。')
        batch = [dict(first, text=first['text'][:len(first['text']) // 2], partial=True)]

    earlier = load_earlier(batch)
    candidates = _fit_candidates(earlier, lambda items: budget.input_tokens(cfg, build(messages, items)) <= space)
    return batch, candidates, build(messages, candidates)


def checkpoint(batch, reason, *, more, resume):
    last = batch[-1]
    complete = [it for it in batch if not it.get('partial') and it['chunk'] == it['chunks'] - 1]
    mark = ({'through_message_id': complete[-1]['id'], 'through_position': complete[-1]['position'] + 1,
             'through_anchors': [it['id'] for it in complete[-8:]]} if complete
            else {'through_message_id': None, 'through_position': batch[0]['position'], 'next_message_id': batch[0]['id']})
    mark.update(messages=len(batch), chars=sum(len(it['text']) for it in batch), reason=reason,
                covers={'from': batch[0]['time'].isoformat(), 'to': last['time'].isoformat()})
    progress = ({'message_id': last['id'], 'next_chunk': last['chunk'] + 1}
                if last['chunk'] < last['chunks'] - 1 else None)
    if last.get('partial'):
        progress = {'message_id': last['id'], 'next_chunk': last['chunk'],
                    'offset': last.get('offset', 0) + len(last['text'])}
    if progress:
        mark['progress'] = dict(progress, version=last['version'])
    if more:
        # Only the truncated span needs the smaller request. Later chat uses the current capacity.
        mark['next_batch_limit'] = MAX_OUTPUT_TOKENS // 64
        if (end := resume.get('retry_through')) and not any(it['id'] == end for it in complete):
            mark.update(retry_through=end, next_batch_limit=resume['next_batch_limit'],
                        next_batch_chars=resume['next_batch_chars'])
    return mark


def chat_source(batch, refs=None):
    # The whole batch informed the draft. Only the cited lines are evidence.
    versions = {r['id']: r['version'] for r in batch}
    if isinstance(refs, list) and refs and all(type(n) is int and 1 <= n <= len(batch) for n in refs):
        batch = [batch[n - 1] for n in sorted(set(refs))]
    ids = list(dict.fromkeys(r['id'] for r in batch))
    return {'kind': 'chat', 'from': batch[0]['time'].isoformat(), 'to': batch[-1]['time'].isoformat(),
            'message_ids': ids, 'count': len(ids), 'versions': versions,
            'version': chat_source_version(versions, ids)}


def recovery_source(item, visible, saved_at):
    key, ids = item['source_key'], item['message_ids']
    # Legacy keys include the full input window, even when only one line was cited.
    if key.startswith('chat:') and not item.get('deferred'):
        ids = [part.split('#', 1)[0].split('@', 1)[0] for part in key[5:].split('|')]
    if not key or not ids:
        return None
    source = item['source'] if isinstance(item.get('source'), dict) else {}
    versions = verified_versions(visible, ids, source.get('versions'), saved_at)
    if not versions:
        return None
    evidence = chat_source([visible[mid] for mid in dict.fromkeys(ids)])
    return {**source, **evidence, 'versions': versions}


def source_key(batch, ids):
    parts = []
    for row in batch:
        if row['id'] not in ids:
            continue
        # Distinguish prefixes that start at the same offset but cover different amounts of text.
        key = row['id']
        if row['chunk']:
            key += f"#{row['chunk']}"
        if row.get('offset') or row.get('partial'):
            offset = row.get('offset', 0)
            key += f'@{offset}'
            if row.get('partial'):
                key += f"-{offset + len(row['text'])}"
        parts.append(key)
    return 'chat:' + '|'.join(parts)


def erase_experience_drafts(store, role, memory_id):
    """Scrub live/legacy ledgers for an erased memory while leaving unrelated drafts intact."""
    from veil.paths import atomic_write_bytes

    base = store.root / role
    ledger, failures = base / REVIEW_LEDGER, base / FAILURE_LEDGER
    with store.mutex:
        records, writes = {}, {}
        for path in (failures, *base.glob(f'archive/{REVIEW_ARCHIVE_PREFIX}*/{REVIEW_LEDGER}'), ledger):
            if path.is_file():
                rows = records[path] = []
                for raw in path.read_bytes().splitlines(keepends=True):
                    try:
                        row = json.loads(raw)
                    except (ValueError, UnicodeError):
                        row = None
                    rows.append((raw, row if isinstance(row, dict) else None))
        refs = {(r.get('source_key') or '', r.get('ref')) for _, r in records.get(ledger, ())
                if r and r.get('kind') == 'recovery-state' and r.get('memory_id') == memory_id}
        legacy_refs = {ref for _, ref in refs if isinstance(ref, str) and ref.startswith('legacy:')}
        needles = [memory_id.encode(), *(ref.encode() for ref in legacy_refs)]
        for path, rows in records.items():
            lines, changed = [raw for raw, _ in rows], False
            for idx, (raw, row) in enumerate(rows):
                if row is None:
                    if any(key in raw for key in needles):
                        raise ValueError('Damaged experience record may belong to the memory being erased')
                    continue
                source = row.get('source_key') or ''
                target = (memory_id in (row.get('id'), row.get('memory_id'), row.get('update'))
                          or (path == failures and bool(row.get('draft')) and legacy_failure_ref(row) in legacy_refs))
                updates = {k: '' for k in ('title', 'text', 'draft', 'seen', 'output') if target and row.get(k)}
                items = row.get('items') or []
                kept = []
                for i, item in review_slots(row):
                    if isinstance(item, dict):
                        ref = item['ref']
                        if (item.get('id') or row.get('memory_id')) == memory_id or (source, ref) in refs or ref in legacy_refs:
                            continue
                    # Only shifted entries need an explicit identity to survive erasure.
                    kept.append(item if i != len(kept) else items[i])
                if len(kept) != len(items):
                    updates['items'] = kept
                if target and not kept and row.get('kind') in ('deferred-update', 'update-pending-review'):
                    lines[idx], changed = b'', True
                elif updates:
                    lines[idx], changed = (json.dumps({**row, **updates}, ensure_ascii=False) + '\n').encode(), True
            if changed:
                writes[path] = b''.join(lines)
        for path, data in writes.items():
            atomic_write_bytes(path, data)


def recovery_items(rows):
    reviews, states = {}, {}
    for row in rows:
        if row.get('kind') == 'recovery-state':
            states[str(row.get('source_key') or ''), str(row.get('ref') or '')] = row
        if row.get('kind') != 'manual-review':
            continue
        for _, raw in review_slots(row):
            if not isinstance(raw, dict):
                continue
            item = {
                **raw, 'kind': raw.get('kind') or ('update' if row.get('memory_id') else 'entry'),
                'entry_index': int(raw.get('entry_index') or 0),
                'source_key': str(row.get('source_key') or ''),
                'covers': list(row.get('covers') or raw.get('covers') or []),
                'message_ids': list(row.get('message_ids') or raw.get('message_ids') or []),
                'source': row.get('source') or raw.get('source'), 'legacy': bool(row.get('legacy')),
                'time': raw.get('failure_time') or row.get('time') or '',
            }
            reviews[item['source_key'], item['ref']] = item
    for key, item in reviews.items():
        state = states.get(key) or {}
        status = 'historical' if item.get('dismissed_at') else str(state.get('status') or '')
        last_error = str(state.get('last_error') or '')
        if not status:
            if item.get('deferred') and not item.get('legacy'):
                status, last_error = 'pending', 'target locked during write'
            elif item['kind'] == 'update' and not isinstance(item.get('seen'), str):
                status, last_error = 'needs-review', 'missing source version'
            elif not item['source_key'] or not item['message_ids']:
                status, last_error = 'needs-source', 'legacy record has no source window'
            elif item.get('problem') not in ('', None, 'fact_mismatch'):
                status, last_error = 'needs-review', 'draft still fails quality review'
            else:
                status = 'pending'
        item.update(status=status, attempts=int(state.get('attempts') or 0), last_error=last_error,
                    next_retry_at=str(state.get('next_retry_at') or ''),
                    memory_id=str(state.get('memory_id') or item.get('id') or ''),
                    event_id=str(state.get('event_id') or ''))
    return sorted(reviews.values(), key=lambda it: it['time'])


def recovery_counts(items):
    counts = dict.fromkeys(('pending', 'needs-review', 'needs-source', 'recovered', 'covered', 'historical', 'archived'), 0)
    for it in items:
        if it['status'] in counts:
            counts[it['status']] += 1
    return {'total': len(items), **counts}
