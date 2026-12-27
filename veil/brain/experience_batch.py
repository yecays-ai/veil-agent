"""Select a resumable slice of visible chat and identify its evidence and checkpoint."""
from datetime import timedelta

from veil.brain.recent_experiences import chat_source_version, visible_chat
from veil.brain.storage.primitives import aware_record_time, narrative_parts
from veil.core.agent_types import message_id_for

BACKFILL = timedelta(days=3)
MESSAGE_CHARS = 1500
REQUEST_CHARS = 12000
MAX_OUTPUT_TOKENS = 8000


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
