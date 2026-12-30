"""Read-only memory tool responses: catalog, exact reads, timelines and versions."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from sqlite3 import Error as SQLiteError

from veil.brain.memory_tool_protocol import MemoryToolResult, ReadPages
from veil.brain.storage.brain_read import (
    BrainRead,
    event_bodies,
    raw_markdown,
    resolved_event_body,
    stage_reasons,
)
from veil.brain.storage.primitives import (
    archived_card,
    card_revision,
    public_memory_visible,
    record_wall_time,
    split_frontmatter,
)
from veil.core.facts import text_page


def date_bound(value, *, upper):
    """Parse an optional YYYY-MM-DD bound; None when empty. Raises ValueError when invalid."""
    if value in (None, ''):
        return None
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value.strip()):
        raise ValueError('dates must be YYYY-MM-DD')
    day = datetime.strptime(value.strip(), '%Y-%m-%d')
    return day.replace(hour=23, minute=59, second=59, microsecond=999999) if upper else day


def bound_memory_result(result, result_limit):
    raw = result.encode('utf-8')
    if len(raw) <= result_limit:
        return result
    suffix = b'\n[truncated]'[:max(0, result_limit)]
    return (raw[:max(0, result_limit - len(suffix))] + suffix).decode('utf-8', errors='ignore')


class MemoryReadPage(MemoryToolResult):
    def __new__(cls, page, proof=None):
        result = super().__new__(cls, json.dumps(page, ensure_ascii=False), page['memory_id'],
                                 complete_read=bool(proof and proof.spans == ((0, proof.size),)))
        result.page, result.proof = page, proof
        if proof is None:
            result.memory_receipt = None
        return result

    def clip_page(self, length):
        page, start = self.page, self.page['offset']
        if not length:
            tool = 'read_memory' if self.proof else 'memory_history'
            return f"Retry {tool}(memory_id={page['memory_id']!r}, limit=1)."
        chunk = page['text'][:length]
        end = start + len(chunk)
        fields = {k: v for k, v in page.items() if k not in ('related_memories', 'revision_sources')}
        next_offset = end if len(chunk) < len(page['text']) else page['next_offset']
        proof = self.proof._replace(spans=((start, end),)) if self.proof else None
        return MemoryReadPage(dict(fields, text=chunk, next_offset=next_offset), proof)


class MemoryLookup:
    def __init__(self, memory):
        self.memory = memory

    @staticmethod
    def _library_stats(records, stamps, counts):
        events, archived = counts
        size = sum(size for _, _, size in records.values())
        latest = max((stamp for stamp in stamps.values() if stamp is not None), default=None)
        parts = [f'{len(records)} memories']
        if events:
            parts.append(f'{events} events')
        if archived:
            parts.append(f'{archived} archived')
        if latest:
            parts.append(f'newest {latest:%Y-%m-%d}')
        if size:
            parts.append(f'{max(1, round(size / 1024 / 1024))} MB')
        return ', '.join(parts)

    def catalog(self, args, result_limit):
        count = args.get('count')
        if count is not None and (type(count) is not int or count < 1):
            return 'count must be a positive integer.', '被拒绝', 'mem_shelf'
        after = args.get('after', '')
        if not isinstance(after, str) or (after and not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', after)):
            return 'The memory catalog cursor is invalid. Restart the listing without a cursor.', '被拒绝', 'mem_shelf'
        order = args.get('order', 'id')
        if order not in ('id', 'newest', 'oldest'):
            return 'order must be "id", "newest" or "oldest".', '被拒绝', 'mem_shelf'
        try:
            created_from = date_bound(args.get('created_from'), upper=False)
            created_to = date_bound(args.get('created_to'), upper=True)
        except ValueError:
            return 'created_from and created_to must be dates written YYYY-MM-DD.', '被拒绝', 'mem_shelf'
        if created_from and created_to and created_from > created_to:
            return 'created_from cannot be later than created_to.', '被拒绝', 'mem_shelf'
        with BrainRead(self.memory.brain_authority.db_path) as reader:
            records, counts = reader.catalog_snapshot()
        for key in self.memory.replacing_ids:
            records.pop(key, None)
        stamps = {key: record_wall_time(created) for key, (_, created, _) in records.items()}
        stats = self._library_stats(records, stamps, counts)
        pending_ids = args.get('_pending_ids')
        matching = [key for key, stamp in stamps.items()
                    if (pending_ids is None or key in pending_ids)
                    and (not created_from or stamp and stamp >= created_from) and (not created_to or stamp and stamp <= created_to)]
        if order == 'id':
            keys = sorted(key for key in matching if key > after)
        else:
            keys = sorted(matching, key=lambda key: (stamps[key] or datetime.min, key), reverse=order == 'newest')
            if after:
                if after not in keys:
                    return ('The catalog cursor no longer points to a listed memory. '
                            'Restart the listing without a cursor.'), '被拒绝', 'mem_shelf'
                keys = keys[keys.index(after) + 1:]
        page, result = [], None
        for key in keys[:count]:
            stamp = stamps[key]
            item = {'memory_id': key, 'title': records[key][0][:80], 'created': stamp.strftime('%Y-%m-%d') if stamp else ''}
            candidate = page + [item]
            encoded = json.dumps({'stats': stats, 'total': len(matching), 'items': candidate,
                                  'next_after': key if len(keys) > len(candidate) else ''}, ensure_ascii=False)
            if len(encoded.encode('utf-8')) > result_limit:
                break
            page, result = candidate, encoded
        if keys and not page:
            return 'The result limit is too small to return one complete catalog entry.', '出错', 'mem_shelf'
        empty = {'stats': stats, 'total': len(matching), 'items': [], 'next_after': ''}
        return result or json.dumps(empty, ensure_ascii=False), '成功', '记忆目录'

    def read(self, args, result_limit, *, panel=False):
        key, offset = args.get('memory_id'), args.get('offset', 0)
        if not isinstance(key, str):
            return 'The memory ID or content offset is invalid.', '被拒绝', 'read_memory'
        with BrainRead(self.memory.brain_authority.db_path) as reader:
            reader.connection.execute('BEGIN')
            record = reader.memory(key)
            visible = public_memory_visible(record) or (panel and archived_card(record) and not record.get('is_hidden'))
            if not visible or key in self.memory.replacing_ids:
                return 'This memory does not exist or cannot be read.', '被拒绝', 'read_memory'
            event = event_bodies(reader.connection, (key,)).get(key)
            if event:
                record['body'] = resolved_event_body(record['body'], *event[1:], archived=archived_card(record))
            revision = card_revision(record)
            title = record.get('title') or record.get('name') or key
            if event and record['raw_markdown'] == b'' and not record['why_remembered']:
                record['why_remembered'] = stage_reasons(reader.connection, [event[0]]).get(event[0], '')
            raw = raw_markdown(record) or ''
            if isinstance(record['raw_markdown'], str):
                # Old cards can store the entire imported Markdown, not just its header.
                header = split_frontmatter(raw)
                raw = (''.join(header[:-1]) if header else '') + record['body']
            try:
                related = [r for r in reader.related_memory_refs(key) if r['memory_id'] not in self.memory.replacing_ids] if not offset else []
            except SQLiteError:
                related = []
            extra = {'related_memories': related} if related else {}
            if not offset and (refs := reader.revision_sources(event[0] if event else None, key)):
                extra['revision_sources'] = refs
        result = self._page(args, raw, extra, result_limit, f'{title[:80]}（{key}）', event[0] if event else None,
                            revision=revision)
        if result[1] == '成功' and not panel:
            self.memory.mark_surfaced({key: result[0].proof})
        return result

    @staticmethod
    def _page(args, raw, extra, result_limit, summary, event_id=None, *, revision=None):
        key, offset = args['memory_id'], args.get('offset', 0)
        if type(offset) is not int or offset < 0:
            return 'The memory offset is invalid.', '被拒绝', summary
        version = hashlib.sha256(raw.encode('utf-8')).hexdigest()
        if (offset and args.get('version') != version) or (args.get('version') and args['version'] != version):
            return 'The memory changed or its version is missing. Re-read it from offset=0, then retry.', '被拒绝', summary
        if offset > len(raw):
            return 'The requested offset is beyond the current memory length. Re-read it from offset=0.', '被拒绝', summary
        limit = args.get('limit')
        if limit is not None and (type(limit) is not int or limit < 1):
            return 'limit must be a positive integer.', '被拒绝', summary
        result = text_page(key, raw, offset, version, result_limit, id_field='memory_id', limit=limit,
                           metadata={'event_id': event_id} if event_id else None,
                           optional=extra)
        if result is None:
            return 'The result limit is too small to return the requested memory content.', '出错', summary
        page = json.loads(result)
        proof = ReadPages(revision, version, len(raw), ((offset, offset + len(page['text'])),)) if revision else None
        return MemoryReadPage(page, proof), '成功', summary

    def timeline(self, args, events):
        event_id = args.get('event_id')
        if events is None:
            return 'The event timeline is not available for this role.', '被拒绝', 'memory_timeline'
        if not isinstance(event_id, str) or not event_id.strip():
            return 'event_id is required.', '被拒绝', 'memory_timeline'
        offset = args.get('offset') or 0
        out = events.timeline(event_id.strip(), offset=offset, limit=args.get('limit'))
        if not out:
            return 'No experience with that id; nothing was read.', '被拒绝', event_id[:40]
        result_text = out[0]
        if (proof := result_text.read_revision) and proof[0] not in self.memory.replacing_ids:
            self.memory.mark_surfaced({proof[0]: proof[1]})
        return result_text, '成功', event_id[:40]

    def history(self, args, result_limit):
        memory_id = args.get('memory_id')
        if not isinstance(memory_id, str) or not memory_id or memory_id in self.memory.replacing_ids:
            return 'This memory is archived, deleted, or unavailable.', '被拒绝', str(memory_id or 'memory_history')
        with BrainRead(self.memory.brain_authority.db_path) as reader:
            reader.connection.execute('BEGIN')
            entry = reader.memory(memory_id)
            if not public_memory_visible(entry):
                return 'This memory is archived, deleted, or unavailable.', '被拒绝', memory_id
            rows = reader.model_versions(memory_id)
        summary = entry.get('title') or entry.get('name') or memory_id
        if not rows:
            return 'This memory has no earlier versions edited by you.', '成功', f'历史：{summary}'
        rendered = '\n\n---\n\n'.join(
            f"Time: {row['time']}\nChanged fields: {', '.join(row['fields']) or 'not recorded'}\n"
            f"Reason for this operation: {row.get('operation_reason') or 'not provided'}\n"
            f"Why this memory matters (why_remembered): {row.get('why_remembered') or 'not provided'}\n"
            f"Complete memory before the change:\n{row['old_content']}"
            for row in rows)
        return self._page(args, rendered, {}, result_limit, f'历史：{summary}（{len(rows)} 个旧版本）')
