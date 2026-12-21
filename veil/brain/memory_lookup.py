"""Read-only memory tool responses: catalog, exact reads, timelines and versions."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import re
from sqlite3 import Error as SQLiteError

from veil.brain.memory_tool_protocol import MemoryToolResult, render_memory_read_page
from veil.brain.storage.brain_read import (
    BrainRead, linked_events, raw_markdown, stage_reasons,
)
from veil.brain.storage.primitives import public_memory_visible, record_wall_time

CATALOG_PAGE = 5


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
    return raw[:result_limit].decode('utf-8', errors='ignore') + '\n[truncated]'


class MemoryLookup:
    def __init__(self, memory):
        self.memory = memory

    def _catalog_snapshot(self):
        with BrainRead(self.memory.brain_authority.db_path) as reader:
            return reader.catalog_snapshot()

    @staticmethod
    def _public_memory(row):
        return public_memory_visible(row)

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
        after = args.get('after', '')
        if not isinstance(after, str) or (after and not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', after)):
            return 'The memory catalog cursor is invalid. Restart the listing without a cursor.', '被拒绝', 'memory_catalog'
        order = args.get('order', 'id')
        if order not in ('id', 'newest', 'oldest'):
            return 'order must be "id", "newest" or "oldest".', '被拒绝', 'memory_catalog'
        try:
            created_from = date_bound(args.get('created_from'), upper=False)
            created_to = date_bound(args.get('created_to'), upper=True)
        except ValueError:
            return 'created_from and created_to must be dates written YYYY-MM-DD.', '被拒绝', 'memory_catalog'
        if created_from and created_to and created_from > created_to:
            return 'created_from cannot be later than created_to.', '被拒绝', 'memory_catalog'
        records, counts = self._catalog_snapshot()
        stamps = {key: record_wall_time(created) for key, (_, created, _) in records.items()}
        stats = self._library_stats(records, stamps, counts)
        if created_from or created_to:
            # A memory whose creation time cannot be read cannot prove it is inside the period: leave it out.
            matching = [key for key, stamp in stamps.items() if stamp is not None
                        and (not created_from or stamp >= created_from) and (not created_to or stamp <= created_to)]
        else:
            matching = list(records)
        if order == 'id':
            keys = sorted(matching)
            keys = [key for key in keys if key > after]
        else:
            keys = sorted(matching, key=lambda key: (stamps[key] or datetime.min, key), reverse=order == 'newest')
            if after:
                if after not in keys:
                    return ('The catalog cursor no longer points to a listed memory. '
                            'Restart the listing without a cursor.'), '被拒绝', 'memory_catalog'
                keys = keys[keys.index(after) + 1:]
        page = []
        for key in keys[:CATALOG_PAGE]:
            stamp = stamps[key]
            item = {'memory_id': key, 'title': records[key][0][:80], 'created': stamp.strftime('%Y-%m-%d') if stamp else ''}
            candidate = page + [item]
            result = json.dumps({'stats': stats, 'total': len(matching), 'items': candidate,
                                 'next_after': key if len(keys) > len(candidate) else ''}, ensure_ascii=False)
            if len(result.encode('utf-8')) > result_limit:
                break
            page = candidate
        if keys and not page:
            return 'The result limit is too small to return one complete catalog entry.', '出错', 'memory_catalog'
        cursor = page[-1]['memory_id'] if len(keys) > len(page) else ''
        return json.dumps({'stats': stats, 'total': len(matching), 'items': page, 'next_after': cursor}, ensure_ascii=False), '成功', '记忆目录'

    def read(self, args, result_limit):
        key, offset = args.get('memory_id'), args.get('offset', 0)
        if not isinstance(key, str) or type(offset) is not int or offset < 0:
            return 'The memory ID or content offset is invalid.', '被拒绝', 'memory_read'
        with BrainRead(self.memory.brain_authority.db_path) as reader:
            reader.connection.execute('BEGIN')
            record = reader.memory(key)
            if not self._public_memory(record):
                return 'This memory does not exist or cannot be read.', '被拒绝', 'memory_read'
            title = record.get('title') or record.get('name') or key
            if record['raw_markdown'] == b'' and not record['why_remembered']:
                if event := linked_events(reader.connection, (key,)).get(key):
                    record['why_remembered'] = stage_reasons(reader.connection, [event[0]]).get(event[0], '')
            raw = raw_markdown(record) or ''
            version = hashlib.sha256(raw.encode('utf-8')).hexdigest()
            if (offset and args.get('version') != version) or (args.get('version') and args['version'] != version):
                return 'The memory changed or its version is missing. Re-read it from offset=0, then retry.', '被拒绝', 'memory_read'
            if offset > len(raw):
                return 'The requested offset is beyond the current memory length. Re-read it from offset=0.', '被拒绝', 'memory_read'
            try:
                related = reader.related_memory_refs(key, self._public_memory) if offset == 0 else []
            except SQLiteError:
                related = []
        result = render_memory_read_page(key, raw, offset, version, related, result_limit)
        if result is None:
            return 'The result limit is too small to return the requested memory content.', '出错', 'memory_read'
        self.memory.mark_surfaced([key])
        return result, '成功', f'{title[:80]}（{key}）'

    def timeline(self, args, events):
        event_id = args.get('event_id')
        if events is None:
            return 'The event timeline is not available for this role.', '被拒绝', 'memory_timeline'
        if not isinstance(event_id, str) or not event_id.strip():
            return 'event_id is required.', '被拒绝', 'memory_timeline'
        text = events.timeline(event_id.strip(), offset=args.get('offset') or 0,
                               limit=args.get('limit'))
        if not text:
            return 'No experience with that id; nothing was read.', '被拒绝', event_id[:40]
        rendered, next_offset, total = text
        feedback = rendered + f'\nnext_offset: {next_offset}' + ('' if next_offset is not None else f'\ntotal: {total}')
        return MemoryToolResult(feedback, event_id.strip(), stage_count=total), '成功', event_id[:40]

    def history(self, args, result_limit):
        memory_id = args.get('memory_id')
        if not isinstance(memory_id, str) or not memory_id:
            return 'This memory is archived, deleted, or unavailable.', '被拒绝', str(memory_id or 'memory_history')
        # Do not authorize historical text from an older cached visibility result.
        # Read the current record and its versions in one BrainRead snapshot.
        def _read_history(reader):
            reader.connection.execute('BEGIN')
            entry = reader.memory(memory_id)
            if not self._public_memory(entry):
                return entry, []
            return entry, list(reversed(reader.versions(memory_id)))

        entry, rows = self.memory._brain_read(_read_history, default=(None, []))
        self.memory._visible_rows({memory_id}, {memory_id: entry} if entry is not None else {})
        if not self._public_memory(entry):
            return 'This memory is archived, deleted, or unavailable.', '被拒绝', memory_id
        summary = entry.get('title') or entry.get('name') or memory_id
        if not rows:
            return 'This memory has no earlier versions edited by you.', '成功', f'历史：{summary}'
        rendered = '\n\n---\n\n'.join(
            f"Time: {row['time']}\nChanged fields: {', '.join(row['fields']) or 'not recorded'}\n"
            f"Reason for this operation: {row.get('operation_reason') or 'not provided'}\n"
            f"Why this memory matters (why_remembered): {row.get('why_remembered') or 'not provided'}\n"
            + (f"Legacy undifferentiated reason field: {row['reason']}\n" if row.get('reason') else '')
            + f"Complete memory before the change:\n{row['old_content']}"
            for row in rows)
        return bound_memory_result(rendered, result_limit), '成功', f'历史：{summary}（{len(rows)} 个旧版本）'
