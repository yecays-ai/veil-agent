"""Read-only memory tool responses: catalog, exact reads, timelines and versions."""

from datetime import datetime
import hashlib
import json
import re
from sqlite3 import Error as SQLiteError

from veil.brain.memory_tool_protocol import MemoryToolResult, render_memory_read_page
from veil.brain.storage.brain_read import BrainRead
from veil.brain.storage.veil_brain import parse_frontmatter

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

    def _visible_records(self):
        try:
            with BrainRead(self.memory.brain_authority.db_path) as reader:
                entries = reader.panel_entries(limit=10000)
                records = {}
                for entry in entries:
                    if self._public_memory(entry):
                        records[entry['memory_id']] = (entry['title'], reader.raw(entry['memory_id']) or '')
                return records
        except Exception:
            return {}

    @staticmethod
    def _public_memory(row):
        return (row and not row.get('is_hidden') and not row.get('delete_pending')
                and not row.get('is_deleted') and not row.get('is_tombstone')
                and row['bucket'] in ('dynamic', 'permanent')
                and (row.get('type') or row['bucket']).casefold() in ('dynamic', 'permanent', 'feel'))

    @staticmethod
    def _created_of(raw):
        """Creation time as written in the memory (local time, offset dropped); None if unreadable."""
        created = parse_frontmatter(raw)[0].get('created')
        if not isinstance(created, str) or not created.strip():
            return None
        try:
            return datetime.fromisoformat(created.strip().replace('Z', '+00:00')).replace(tzinfo=None)
        except ValueError:
            return None

    def _library_stats(self, records, stamps):
        """One status line for memory_catalog: counts, newest write and size from Brain."""
        events = sum(1 for _, raw in records.values() if 'import_marker:' in raw[:600])
        try:
            with BrainRead(self.memory.brain_authority.db_path) as reader:
                archived = len(reader.archived(limit=10000))
        except Exception:
            archived = 0
        size = sum(len(raw.encode('utf-8')) for _, raw in records.values())
        latest = max((stamp for stamp in stamps.values() if stamp is not None), default=None)
        newest = latest.strftime('%Y-%m-%d') if latest else ''
        parts = [f'{len(records)} memories']
        if events:
            parts.append(f'{events} events')
        if archived:
            parts.append(f'{archived} archived')
        if newest:
            parts.append(f'newest {newest}')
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
        records = self._visible_records()
        stamps = {key: self._created_of(raw) for key, (_, raw) in records.items()}
        stats = self._library_stats(records, stamps)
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
            record = reader.memory(key)
            if not self._public_memory(record):
                return 'This memory does not exist or cannot be read.', '被拒绝', 'memory_read'
            title, raw = record.get('title') or record.get('name') or key, record['raw_markdown'] or ''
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
        # Do not authorize historical text from an older cached visibility result.
        # The current record is the authority, the same as automatic recall.
        if (not isinstance(memory_id, str) or not self.memory.refresh_visibility(memory_id)
                or not self.memory.visible([(memory_id, '')])):
            return 'This memory is archived, deleted, or unavailable.', '被拒绝', str(memory_id or 'memory_history')
        entry = self.memory._brain_read(lambda reader: reader.memory(memory_id))
        if not self._public_memory(entry):
            return 'This memory is archived, deleted, or unavailable.', '被拒绝', memory_id
        summary = entry.get('title') or entry.get('name') or memory_id
        rows = [row for row in self.memory.store.read(f'{self.memory.cfg.id}/memory-versions.jsonl')
                if row.get('memory_id') == memory_id]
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
