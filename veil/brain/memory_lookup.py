"""Read-only memory tool responses: catalog, exact reads, timelines and versions."""

from datetime import datetime
import hashlib
import json
import re
import sqlite3
from sqlite3 import Error as SQLiteError
import time

from veil.brain.memory_tool_protocol import MemoryToolResult, render_memory_read_page
from veil.brain.recall.brain_retrieval import search_rows as brain_retrieval_search
from veil.brain.storage.brain_authority import settle_vector_billing, start_vector_billing
from veil.brain.storage.brain_read import BrainRead, LOOKUP_TYPES, raw_markdown, recall_visible, record_wall_time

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
        return (recall_visible(row) and not row.get('is_hidden')
                and (row.get('type') or row['bucket']).casefold() in LOOKUP_TYPES)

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
            record = reader.memory(key)
            if not self._public_memory(record):
                return 'This memory does not exist or cannot be read.', '被拒绝', 'memory_read'
            title = record.get('title') or record.get('name') or key
            raw = raw_markdown(record['body'], record['raw_markdown']) or ''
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
        rows = list(reversed(self.memory._brain_read(lambda reader: reader.versions(memory_id), default=[])))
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


class MemoryCandidateMixin:
    def search_candidates(self, query, asked, *, prefetched=None, prefetched_timeout=None):
        """Ranked Brain rows from hybrid search, with local BM25 fallback.

        When the judge already started the embedding for this exact query, this method reuses
        that vector so one turn pays for one embedding call and one budget settlement.
        """
        if getattr(self, 'last_recall_debug', None) is None:
            self.last_recall_debug = {}
        settings = dict(getattr(self, 'retrieval_settings', None) or {'backend': 'brain'})
        brain_db = self.store.root / self.cfg.id / 'brain.db'
        cfg = getattr(self, 'cfg', None)
        model = str(((getattr(cfg, 'memory', None) or {}).get('model')) or '').strip()
        if not brain_db.is_file():
            self.last_recall_debug['retrieval'] = {'backend': 'brain',
                                                   'failed': 'FileNotFoundError'}
            return []
        shared_error = ''
        embedding_wait_ms = None
        try:
            if prefetched is not None:
                wait = prefetched_timeout if prefetched_timeout and prefetched_timeout > 0 else 30.0
                wait_started = time.monotonic()
                try:
                    shared_vector = prefetched.result(timeout=wait)
                except Exception as exc:
                    shared_error = type(exc).__name__
                    raise RuntimeError('prefetched_embedding_failed') from exc
                finally:
                    embedding_wait_ms = round((time.monotonic() - wait_started) * 1000, 1)
                if shared_vector is not None:
                    # The judge already reserved and settled the embedding for this query.
                    rows, meta = brain_retrieval_search(
                        brain_db, query, limit=asked, query_vector=shared_vector,
                        settings=settings, model=model)
                    self.last_recall_debug['retrieval'] = {
                        'backend': 'brain', 'embedding': 'shared',
                        'embedding_wait_ms': embedding_wait_ms, **meta}
                    return rows
            embedder = self.embedder()
            if embedder is None:
                raise RuntimeError('embedder unavailable')
            budget = getattr(self, 'budget', None)
            reservation = meter = rate = None
            if budget is not None:
                reservation, meter, rate = start_vector_billing(
                    budget, self.cfg, embedder, max(512, len(query.encode('utf-8'))))
            # Keep the query vector for other consumers without a second embedding call.
            try:
                rows, meta = brain_retrieval_search(
                    brain_db, query, limit=asked, embedder=meter or embedder, settings=settings, model=model)
            finally:
                settle_vector_billing(budget, reservation, meter, rate)
            self.last_recall_debug['retrieval'] = {'backend': 'brain', **meta}
            return rows
        except Exception as exc:
            self.last_recall_debug['retrieval'] = {'backend': 'brain',
                                                   'fallback': type(exc).__name__}
            if shared_error:
                self.last_recall_debug['retrieval']['embedding_wait_ms'] = embedding_wait_ms
                self.last_recall_debug['retrieval']['embedding_failure'] = shared_error
                self.last_recall_debug['retrieval']['shared_embedding'] = 'failed'
            try:
                self.store.append(self.diagnostics, {
                    'time': self.budget.clock() if getattr(self, 'budget', None) else '',
                    'code': 'brain_retrieval_fallback',
                    'error_type': type(exc).__name__})
            except Exception:
                pass
        # Vector side unavailable: fall back to the local BM25 channel and record diagnostics.
        try:
            rows, meta = brain_retrieval_search(
                brain_db, query, limit=asked, embedder=None, settings=settings, model=model)
            previous = self.last_recall_debug.get('retrieval') or {}
            self.last_recall_debug['retrieval'] = {
                **previous, 'backend': 'brain', 'degraded': 'keyword_only', **meta}
            return rows
        except Exception as exc:
            self.last_recall_debug['retrieval'] = {'backend': 'brain',
                                                   'failed': type(exc).__name__}
            try:
                self.store.append(self.diagnostics, {
                    'time': self.budget.clock() if getattr(self, 'budget', None) else '',
                    'code': 'brain_retrieval_unavailable',
                    'error_type': type(exc).__name__})
            except Exception:
                pass
            return []

    def _merge_embedding_wait(self, debug, judge):
        """Record the shared embedding's real wait time in the turn diagnostics.

        judge.last_choice starts its own clock after search_candidates already consumed the same
        future, so its embedding_seconds is usually 0 on the shared path. The retrieval side measured
        the actual wait; copy it over for P4/P5 and keep the source explicit.
        """
        retrieval = debug.get('retrieval') or {}
        wait_ms = retrieval.get('embedding_wait_ms')
        if wait_ms is None:
            return
        debug['judge']['embedding_wait_ms'] = wait_ms
        try:
            judge.last_choice['embedding_wait_ms'] = wait_ms
        except Exception:
            pass

    @staticmethod
    def _recall_metadata(rows):
        metas = {}
        for key, row in rows.items():
            metas[key] = {
                'id': row['id'], 'title': row['title'] or row['name'] or '',
                'created': row['created'] or '', 'type': row['type'] or '',
                'importance': row['importance'],
                'pinned': 'true' if row['pinned'] else '',
                'why_remembered': row.get('why_remembered') or '',
                'last_active': row.get('last_active') or '',
                'effective_importance': row.get('effective_importance'),
                'dynamic_importance': row.get('dynamic_importance'),
                'body': row['body'] or ''}
        return metas

    def experience_candidates(self, keys, *, events):
        from veil.brain.event_memory import is_retired, story_edited_after_save
        from veil.brain.recall.recall_rotation import experience_chain
        from veil.brain.storage.brain_read import recall_visible

        if not keys:
            return {}

        def read(reader):
            reader.connection.execute('BEGIN')
            candidates = reader.experience_candidates(keys, events=events)
            adjacency = reader.experience_adjacency()
            chains = {k: experience_chain(k, lambda node: adjacency.get(node, ()))[1:] for k in candidates}
            neighbours = reader.memories(k for chain in chains.values() for k in chain)
            offers = {}
            for key, row in candidates.items():
                body = row['body']
                if not recall_visible(row) or row['locked'] or not body:
                    continue
                try:
                    event = json.loads(row['event_json']) if row['event_json'] else None
                except ValueError:
                    continue
                if event and (not isinstance(event, dict) or is_retired(event)
                              or story_edited_after_save(row['lan_edited'], event)):
                    continue
                stages = [{'id': other, 'title': neighbours[other]['title'] or neighbours[other]['name'] or ''}
                          for other in chains[key] if recall_visible(neighbours.get(other))]
                item = {'id': key, 'title': row['title'] or row['name'] or '',
                        'written': '', 'text': body, 'whole': True, 'rewritten_times': row['versions'],
                        'full_chars': len(body), 'stages': stages[:4]}
                if event:
                    item.update(event_id=event['event_id'], written=event.get('last_saved_at') or '',
                                stage_count=event.get('stage_count'), story_pending=bool(event.get('story_pending')))
                    item['whole'] = not (item['story_pending'] or body != ' '.join((event.get('story') or '').split()))
                offers[key] = item
            return offers

        return self._brain_read(read, default={},
                                on_error=lambda exc: self.retrieval_failure('experience_candidates', exc))

    def _experience_directories(self, kept, metas, adjacency, size):
        """Ticket 365: {memory_id: one line} for each recalled memory that is one stage of a longer experience: the
        others' dates and titles, so Peter sees the whole thing instead of one slice. Hidden, archived or deleted
        stages are left out; any failure just means no line for that memory."""
        from veil.brain.recall.recall_rotation import directory_line, experience_chain
        lines = {}
        for key, _ in kept:
            try:
                entries = []
                for member in experience_chain(key, lambda node: adjacency.get(node, ())):
                    meta = metas.get(member)
                    if meta is not None:
                        entries.append((member, meta['created'], meta['title']))
                line = directory_line(key, entries, size)
                if line:
                    lines[key] = line
            except Exception as exc:
                self.retrieval_failure('experience_directory', exc)
        return lines

    def _recall_snapshot(self, normal, opening, config):
        from veil.brain.recall.recall_rotation import experience_chain
        from veil.brain.storage.brain_read import recall_visible

        ids = {key for key, _ in normal + opening}

        def read(reader):
            # Copy local facts from one SQLite snapshot; never keep it open across a model call.
            reader.connection.execute('BEGIN')
            events = reader.recall_events()
            adjacency = {}
            if config['directory'] and normal:
                try:
                    adjacency = reader.experience_adjacency()
                except Exception as exc:
                    self.retrieval_failure('experience_directory', exc)
            neighbours = {member for key, _ in normal
                          for member in experience_chain(key, lambda node: adjacency.get(node, ()))}
            rows = reader.memories(ids | neighbours)
            vectors = {}
            if config['dedup']:
                try:
                    vectors = reader.all_vectors(key for key, _ in normal if recall_visible(rows.get(key)))
                except (sqlite3.Error, ValueError) as exc:
                    self.retrieval_failure('recall_vectors', exc)
            return events, adjacency, rows, vectors

        events, adjacency, rows, vectors = self._brain_read(
            read, default=([], {}, None, {}),
            on_error=lambda exc: self.retrieval_failure('recall_visibility', exc))
        visible = self._visible_rows(ids | set(rows or {}), rows)
        ledger = self._event_ledger(events)
        eligible = visible - ledger['cold']
        metas = self._recall_metadata({key: rows[key] for key in visible})
        return eligible, metas, vectors, adjacency, ledger, self._event_stories(events)

    def _recall_pool(self, normal, breath_blocks, association_enabled):

        candidate_ids = {key for key, _ in normal + (breath_blocks if association_enabled else [])}

        def read_pool(reader):
            reader.connection.execute('BEGIN')
            return reader.recall_events(), reader.memories(candidate_ids)

        event_rows, candidate_rows = self._brain_read(
            read_pool, default=([], None),
            on_error=lambda exc: self.retrieval_failure('recall_visibility', exc))
        cold = self._event_ledger(event_rows)['cold']
        visible = self._visible_rows(candidate_ids, candidate_rows)
        normal = [(key, body) for key, body in normal if key not in cold]
        breath_blocks = [(key, body) for key, body in breath_blocks if key not in cold]
        self.last_recall_debug['ombre'] = [key for key, _ in normal]
        pool = self.visible([(key, body) for key, body in normal if key in visible])
        self.last_recall_debug['hidden'] = [
            {'id': key, 'reason': (self._visibility_reason(candidate_rows.get(key))
                                   if candidate_rows is not None else 'unavailable')}
            for key, _ in normal if key not in visible]
        return pool, breath_blocks, cold, visible

