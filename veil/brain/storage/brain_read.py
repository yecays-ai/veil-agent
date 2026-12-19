"""Read-only views of the authoritative Brain SQLite store.

Read-only; no Markdown, embeddings.db or events.jsonl is needed here.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path


def connect_readonly(db_path, *, timeout=5.0, row_factory=sqlite3.Row):
    uri = Path(db_path).resolve().as_uri()
    connection = sqlite3.connect(f'{uri}?mode=ro', uri=True, timeout=timeout)
    connection.row_factory = row_factory
    return connection


ACTIVE_BUCKETS = ('dynamic', 'permanent')
LOOKUP_TYPES = (*ACTIVE_BUCKETS, 'note', 'feel')


def model_recall_rows(connection, fields, tail=''):
    query = (f'SELECT {fields} FROM memories m WHERE m.bucket IN (?,?) '
             "AND m.is_tombstone=0 AND m.is_deleted=0 "
             "AND COALESCE(m.type,'') NOT IN ('archived','letter','plan','i','feel')")
    try:
        return connection.execute(
            query + " AND NOT EXISTS(SELECT 1 FROM delete_requests d "
                    "WHERE d.memory_id=m.id AND d.status='pending')" + tail,
            ACTIVE_BUCKETS).fetchall()
    except sqlite3.OperationalError as exc:
        if 'no such table: delete_requests' not in str(exc).casefold():
            raise
        return connection.execute(query + tail, ACTIVE_BUCKETS).fetchall()


def recall_visible(row):
    """Shared lifecycle rule; explicit lookup additionally restricts hidden/type."""
    return bool(row and not row.get('is_deleted') and not row.get('is_tombstone')
                and not row.get('delete_pending') and row.get('bucket') in ACTIVE_BUCKETS
                and row.get('type') != 'archived')


# Legacy TEXT is the complete card; BLOB stores only its exact UTF-8 header.
RAW_MARKDOWN_SQL = "CASE WHEN typeof(raw_markdown)='blob' THEN CAST(raw_markdown AS TEXT) || body ELSE raw_markdown END"


def native_header(key, title, kind, created, importance, pinned, why):
    fields = [('id', key), ('title', title), ('type', kind), ('created', created),
              ('importance', importance), ('pinned', 'true' if pinned else ''),
              ('why_remembered', why)]
    return '---\n' + ''.join(
        f'{k}: {json.dumps(v) if isinstance(v, str) and v.splitlines() != [v] else v}\n'
        for k, v in fields if v not in (None, '')) + '---\n'


def raw_markdown(row):
    """Render native fields on demand; imported cards retain their original bytes."""
    stored, body = row['raw_markdown'], row['body']
    if stored == b'':
        return native_header(*(row[k] for k in ('id', 'title', 'type', 'created', 'importance',
                                                 'pinned', 'why_remembered'))) + body
    return stored.decode('utf-8') + body if isinstance(stored, bytes) else stored


def record_time(value):
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def aware_record_time(value):
    stamp = record_time(value)
    return stamp if stamp is not None and stamp.tzinfo is not None else None


def record_wall_time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    for candidate in (s, s[:19], s[:10]):
        if stamp := record_time(candidate):
            return stamp.replace(tzinfo=None)
    return None


def library_events(connection, tables, memory_id=None):
    """Read the active event and its first genuine committed reason for each card."""
    index = {}
    where = ' AND memory_id=?' if memory_id else ''
    for event_id, title, linked_mid in connection.execute(
            "SELECT event_id, title, memory_id FROM events WHERE memory_id IS NOT NULL "
            "AND (status IS NULL OR status != 'merged')" + where + " ORDER BY last_at DESC, event_id",
            (memory_id,) if memory_id else ()):
        index.setdefault(linked_mid, {'event_id': event_id, 'title': title or event_id})
    reasons = {}
    if ('event_stages' not in tables or not {'state', 'ord', 'payload_json'} <= {
            row[1] for row in connection.execute('PRAGMA table_info(event_stages)')}):
        return index, reasons
    selected = {row['event_id'] for row in index.values()}
    if not selected:
        return index, reasons
    labels = {'经历整理', '经历整理：按后来的变化重写'}
    event_filter = ' AND event_id=?' if memory_id else ''
    for event_id, payload in connection.execute(
            "SELECT event_id, payload_json FROM event_stages WHERE state='committed'"
            + event_filter + " ORDER BY ord, stage_id", tuple(selected) if memory_id else ()):
        if event_id not in selected or event_id in reasons:
            continue
        try:
            row = json.loads(payload or '{}')
        except (ValueError, TypeError):
            continue
        why = row.get('why') if isinstance(row, dict) else None
        if isinstance(why, str) and why.strip() and why.strip() not in labels:
            reasons[event_id] = why.strip()
    return index, reasons


class BrainRead:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.connection = connect_readonly(db_path)

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def pending_delete_requests(self):
        return [_json(row[0], {}) for row in self.connection.execute(
            "SELECT raw_json FROM delete_requests WHERE status='pending' AND request_id NOT LIKE 'confirmed:%' ORDER BY created_at")]

    def hidden_lifecycle_ids(self):
        return {row[0] for row in self.connection.execute(
            "SELECT memory_id FROM delete_requests WHERE status='pending' UNION "
            "SELECT memory_id FROM tombstones UNION "
            "SELECT id FROM memories WHERE is_deleted OR is_tombstone OR type='archived'")}

    def tombstoned(self, memory_id):
        return self.connection.execute(
            'SELECT 1 FROM tombstones WHERE memory_id=?', (memory_id,)).fetchone() is not None

    def confirmed_delete_pending(self, memory_id):
        return self.connection.execute(
            "SELECT 1 FROM delete_requests WHERE request_id=? AND status='pending'",
            ('confirmed:' + memory_id,)).fetchone() is not None

    def is_pending_delete(self, memory_id):
        try:
            return self.connection.execute(
                "SELECT 1 FROM delete_requests WHERE memory_id=? AND status='pending'",
                (memory_id,)).fetchone() is not None
        except sqlite3.OperationalError:
            return False

    def memory(self, memory_id):
        row = self.connection.execute('SELECT * FROM memories WHERE id=?', (memory_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item['delete_pending'] = self.is_pending_delete(memory_id)
        return item

    def memories(self, ids, *, visibility_only=False):
        ids = tuple(dict.fromkeys(ids))
        if not ids:
            return {}
        fields = 'm.id,m.is_deleted,m.is_tombstone,m.bucket,m.type' if visibility_only else 'm.*'
        query = (f"SELECT {fields}, EXISTS(SELECT 1 FROM delete_requests d "
                 "WHERE d.memory_id=m.id AND d.status='pending') AS delete_pending "
                 "FROM memories m WHERE m.id IN (SELECT value FROM json_each(?))")
        return {row['id']: dict(row) for row in self.connection.execute(query, (json.dumps(ids),))}

    def recently_created(self, since, limit=8):
        from veil.brain.recall.recall_rotation import created_key

        floor = created_key(since.isoformat())
        rows = [(created_key(created), key) for key, created in self.connection.execute(
            'SELECT id,created FROM memories WHERE NOT is_deleted AND NOT is_tombstone')]
        return [key for _, key in sorted(
            ((stamp, key) for stamp, key in rows if stamp[0] == 0 and stamp >= floor), reverse=True)[:limit]]

    def experience_own_saves(self, since, *, events):
        self.connection.execute('BEGIN')
        times = {}
        if events:
            for key, value in self.connection.execute(
                    "SELECT memory_id, json_extract(payload_json, '$.last_saved_at') FROM events "
                    "WHERE memory_id IS NOT NULL AND status IS NOT 'merged' AND json_valid(payload_json)"):
                stamp = aware_record_time(value)
                if stamp is not None and stamp >= times.get(key, since):
                    times[key] = stamp
        for key, encoded in self.connection.execute(
                "SELECT memory_id,sources_json FROM sidecar_state WHERE COALESCE(merged_into,'')=''"):
            for source in _json(encoded, []):
                if not isinstance(source, dict) or source.get('via') not in ('hold', 'rewrite'):
                    continue
                stamp = aware_record_time(source.get('time'))
                if stamp is not None and stamp >= times.get(key, since):
                    times[key] = stamp
        ordered = sorted(times, key=lambda key: (times[key], key), reverse=True)
        return ordered + [key for key in self.recently_created(since) if key not in times]

    def experience_candidates(self, keys, *, events):
        values = ','.join('?' for _ in keys)
        event_join = ("LEFT JOIN events e ON e.event_id=(SELECT e2.event_id FROM events e2 "
                      "WHERE e2.memory_id=m.id AND e2.status IS NOT 'merged' "
                      "ORDER BY e2.last_at DESC,e2.event_id LIMIT 1)") if events else ''
        event = 'e.payload_json AS event_json,e.story AS event_story' if events else 'NULL AS event_json,NULL AS event_story'
        return {row['id']: dict(row) for row in self.connection.execute(
            "SELECT m.id,m.title,m.name,m.body,m.bucket,m.type,m.is_deleted,m.is_tombstone,"
            "s.lan_edited,(SELECT COUNT(*) FROM versions v WHERE v.memory_id=m.id) AS versions,"
            "EXISTS(SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status='pending') AS delete_pending,"
            f"{event} FROM memories m LEFT JOIN sidecar_state s ON s.memory_id=m.id {event_join} "
            f"WHERE m.id IN ({values})", keys)}

    def content(self, memory_id):
        row = self.memory(memory_id)
        return row['body'] if row else None

    def raw(self, memory_id):
        row = self.memory(memory_id)
        return raw_markdown(row) if row else None

    def title(self, memory_id):
        row = self.memory(memory_id)
        return (row.get('title') or row.get('name')) if row else None

    @staticmethod
    def _sidecar(row):
        return {'locked': bool(row and row['locked']),
                'links': _json(row['links_json'], []) if row else [],
                'sources': _json(row['sources_json'], []) if row else [],
                'lan_edited': row['lan_edited'] if row else None,
                'peter_after_lan': row['peter_after_lan'] if row else None,
                'merged_into': row['merged_into'] if row else None}

    def sidecars(self):
        return {row['memory_id']: self._sidecar(row) for row in self.connection.execute(
            'SELECT * FROM sidecar_state')}

    def experience_graph(self):
        rows = self.connection.execute('SELECT memory_id,links_json,merged_into,locked FROM sidecar_state').fetchall()
        merged = {key for key, _, merge, _ in rows if merge}
        locked = {key for key, _, _, lock in rows if lock}
        graph = {}
        for key, raw, _, _ in rows:
            if not key or key in merged:
                continue
            links = _json(raw, [])
            for target in links if isinstance(links, list) else ():
                if isinstance(target, str) and target and target != key and target not in merged:
                    graph.setdefault(key, set()).add(target)
                    graph.setdefault(target, set()).add(key)
        return graph, locked

    def state(self, memory_id):
        return self._sidecar(self.connection.execute(
            'SELECT * FROM sidecar_state WHERE memory_id=?', (memory_id,)).fetchone())

    def version_count(self, memory_id):
        return self.connection.execute(
            'SELECT COUNT(*) FROM versions WHERE memory_id=?', (memory_id,)).fetchone()[0]

    def versions(self, memory_id):
        return [{'seq': row['seq'], 'time': row['time'], 'operation_reason': row['operation_reason'],
                 'why_remembered': row['why_remembered'], 'fields': _json(row['fields_json'], []),
                 'old_content': row['old_content'], 'old_sha256': row['old_sha256']}
                for row in self.connection.execute(
                    'SELECT * FROM versions WHERE memory_id=? ORDER BY seq DESC', (memory_id,))]

    def pinned_ids(self):
        """IDs currently pinned; opening order uses this same column."""
        return [row[0] for row in self.connection.execute(
            'SELECT id FROM memories WHERE pinned=1 AND is_deleted=0 AND is_tombstone=0')]

    def catalog_snapshot(self):
        self.connection.create_function('native_header', 7, native_header, deterministic=True)
        records = {key: (title or key, created, size) for key, title, created, size in self.connection.execute(
            "SELECT m.id,COALESCE(NULLIF(m.title,''),m.name),m.created,"
            "CASE WHEN raw_markdown=x'' THEN LENGTH(CAST(native_header(id,title,type,created,importance,"
            "pinned,why_remembered) AS BLOB)) ELSE LENGTH(CAST(raw_markdown AS BLOB)) END "
            "+ CASE WHEN typeof(raw_markdown)='blob' "
            "THEN LENGTH(CAST(body AS BLOB)) ELSE 0 END "
            "FROM memories m WHERE m.bucket IN ('dynamic','permanent') AND NOT m.is_hidden "
            "AND NOT m.is_deleted AND NOT m.is_tombstone "
            "AND LOWER(COALESCE(NULLIF(m.type,''),m.bucket)) IN (?,?,?,?) "
            "AND NOT EXISTS(SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status='pending')",
            LOOKUP_TYPES)}
        events = self.connection.execute(
            "SELECT COUNT(DISTINCT memory_id) FROM events WHERE status IS NULL OR status!='merged'").fetchone()[0]
        archived = self.connection.execute(
            "SELECT COUNT(*) FROM memories WHERE bucket='archive' AND NOT is_tombstone AND NOT is_deleted"
        ).fetchone()[0]
        return records, (events, archived)

    def panel_entries(self, limit=100, *, active_only=False):
        extra = (" AND m.bucket IN ('dynamic','permanent') AND m.type!='archived' "
                 "AND NOT EXISTS(SELECT 1 FROM delete_requests d "
                 "WHERE d.memory_id=m.id AND d.status='pending')") if active_only else ''
        rows = self.connection.execute(
            'SELECT m.id, m.title, m.name, m.created, m.importance, m.bucket, m.type, '
            'm.is_hidden, m.is_tombstone, m.is_deleted, s.locked, s.merged_into, '
            'EXISTS(SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id '
            "AND d.status='pending') AS delete_pending, "
            '(SELECT COUNT(*) FROM versions v WHERE v.memory_id=m.id) AS versions '
            'FROM memories m LEFT JOIN sidecar_state s ON s.memory_id=m.id '
            'WHERE m.is_tombstone=0 AND m.is_deleted=0' + extra + ' ORDER BY m.created DESC LIMIT ?',
            (limit,)).fetchall()
        return [{'memory_id': row['id'], 'title': row['title'] or row['name'] or row['id'],
                 'time': row['created'], 'importance': row['importance'], 'bucket': row['bucket'],
                 'type': row['type'], 'is_hidden': bool(row['is_hidden']),
                 'locked': bool(row['locked']), 'merged_into': row['merged_into'],
                 'delete_pending': bool(row['delete_pending']),
                 'versions': row['versions']} for row in rows]

    def all_vectors(self, ids=None):
        import array
        args = () if ids is None else tuple(dict.fromkeys(ids))
        query = 'SELECT memory_id,vector FROM vectors'
        if ids is not None:
            if not args:
                return {}
            query += ' WHERE memory_id IN (%s)' % ','.join('?' for _ in args)
        vectors = {}
        for memory_id, blob in self.connection.execute(query, args):
            if blob:
                values = array.array('f')
                values.frombytes(blob)
                vectors[memory_id] = values.tolist()
        return vectors

    def embedding_model(self):
        """The embedding model that produced the stored vectors, when the writer recorded it.

        P6-S1 G-A14: vectors from two embedding models must never be mixed; readers use this to
        degrade to the keyword channel with a diagnostic instead of comparing incompatible vectors."""
        try:
            row = self.connection.execute(
                "SELECT value FROM meta WHERE key='embedding_model'").fetchone()
        except sqlite3.OperationalError:
            return ''
        return str((row[0] if row else '') or '').strip()

    def recall_events(self):
        from veil.brain.storage.brain_events import read_rows

        try:
            return read_rows(self.connection, 'events')
        except (sqlite3.Error, OSError, ValueError):
            # Event ownership is optional for recall: still show verified original fragments.
            return []

    def events(self, limit=100):
        return [{'event_id': row['event_id'], 'title': row['title'], 'status': row['status'],
                 'first_at': row['first_at'], 'last_at': row['last_at'],
                 'story_source': row['story_source']}
                for row in self.connection.execute(
                    'SELECT event_id,title,status,first_at,last_at,story_source FROM events '
                    'ORDER BY first_at DESC LIMIT ?', (limit,))]

    def related_memory_refs(self, key, is_public):
        refs, seen = [], {key}
        for event_id in self._related_events_for_memory(key):
            event = self.event(event_id)
            if not event or event.get('status') == 'merged':
                continue
            target_id = event.get('memory_id')
            if not target_id or target_id in seen:
                continue
            row = self.memory(target_id)
            if not is_public(row) or row.get('dont_surface'):
                continue
            seen.add(target_id)
            refs.append({'memory_id': target_id, 'title': (row.get('title') or target_id)[:80]})
            if len(refs) == 3:
                break
        return refs

    def _related_events_for_memory(self, memory_id):
        row = self.connection.execute(
            "SELECT related_events_json, payload_json FROM events WHERE memory_id=? AND status!='merged' "
            "ORDER BY last_at DESC LIMIT 1", (memory_id,),
        ).fetchone()
        if row is None:
            return []
        imported = _json(row[0], [])
        payload = _json(row[1], {})
        live = payload.get('related_to') if isinstance(payload, dict) else None
        # Imports have a dedicated column; ordinary saves keep their links in the event payload.
        return [event_id for links in (imported, live) if isinstance(links, list)
                for event_id in links if isinstance(event_id, str) and event_id]

    def event(self, event_id):
        from veil.brain.storage import brain_events
        return brain_events.read_event(self.connection, event_id)


def _json(value, default):
    try:
        value = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return default
    return value if value is not None else default


def read_dream_memories(db, memory_id=None):
    """One read snapshot of the role's active memories and their original citations."""
    import hashlib
    from veil.brain.content_safety import contains_secret

    def fingerprint(fields):
        payload = json.dumps(fields, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
        return hashlib.sha256(payload.encode('ascii')).hexdigest()

    if db is None or not db.is_file():
        return []
    with BrainRead(db) as reader:
        conn = reader.connection
        conn.execute('BEGIN')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'memories' not in tables:
            return []
        target = (memory_id,) if memory_id is not None else ()
        status_filter = (" AND NOT EXISTS(SELECT 1 FROM delete_requests d "
                         "WHERE d.memory_id=memories.id AND d.status='pending')"
                         if 'delete_requests' in tables else '')
        rows = conn.execute(
            "SELECT id,title,body,body_sha256,created,last_active,type,bucket,importance,pinned,meaning,why_remembered "
            "FROM memories WHERE is_tombstone=0 AND is_deleted=0 "
            "AND COALESCE(bucket,'')!='archive' AND COALESCE(type,'')!='archived'"
            + status_filter + (' AND id=?' if target else '') + ' ORDER BY created DESC,id DESC',
            target).fetchall()
        if not rows:
            return []
        links, locked = {}, set()
        if 'sidecar_state' in tables:
            if target:
                if reader.state(memory_id)['locked']:
                    locked.add(memory_id)
            else:
                links, locked = reader.experience_graph()

        events_by_mem = {}
        stage_counts = {}
        if 'events' in tables:
            ev_cols = {r[1] for r in conn.execute('PRAGMA table_info(events)')}
            for er in conn.execute('SELECT * FROM events WHERE memory_id IS NOT NULL'
                                   + (' AND memory_id=?' if target else ''), target):
                rec = {'event_id': er['event_id'], 'memory_id': er['memory_id']}
                for opt in ('title', 'story', 'first_at', 'last_at', 'updated_at', 'status'):
                    rec[opt] = er[opt] if opt in ev_cols else ''
                payload = json.loads(er['payload_json'] or '{}') if 'payload_json' in ev_cols else {}
                if rec['status'] == 'uncertain':
                    rec['candidate_links'] = payload.get('candidate_links') or []
                if not payload.get('story_pending'):
                    rec['source_stage'] = payload.get('story_through_id')
                if not payload.get('first_at_known', True):
                    rec['first_at'] = ''
                events_by_mem[er['memory_id']] = rec
        if events_by_mem and 'event_stages' in tables:
            event_target = (events_by_mem[memory_id]['event_id'],) if target else ()
            for sr in conn.execute("SELECT event_id, COUNT(*) AS cnt FROM event_stages WHERE state='committed'"
                                   + (' AND event_id=?' if event_target else '') + ' GROUP BY event_id',
                                   event_target):
                stage_counts[sr['event_id']] = int(sr['cnt'] or 0)

        activation_by_mem = {}
        if 'memory_activation' in tables:
            for ar in conn.execute(
                'SELECT memory_id, delivery_count, distinct_days '
                'FROM memory_activation' + (' WHERE memory_id=?' if target else ''), target,
            ):
                activation_by_mem[ar['memory_id']] = dict(ar)

        direct_event = (events_by_mem.get(memory_id) or {}).get('event_id') if memory_id else None
        user_chat_refs, latest_user_evidence, stage_chat = _dream_chat_evidence(
            conn, tables, memory_id=memory_id, event_id=direct_event)

        memories = []
        for row in rows:
            mid = row['id']
            ev = events_by_mem.get(mid)
            if ev and ev.get('status') == 'closed':
                continue   # a matter at rest (M3): neither new material nor a related anchor
            ev_id = ev['event_id'] if ev else ''
            sc = stage_counts.get(ev_id, 0) if ev_id else 0
            act = activation_by_mem.get(mid) or {}
            chat_refs = set(user_chat_refs.get(mid) or ())
            if ev_id:
                chat_refs.update(user_chat_refs.get('ev:' + ev_id) or ())
            fp = fingerprint([
                mid,
                str(row['title'] or ''),
                row['body_sha256'] or hashlib.sha256((row['body'] or '').encode('utf-8')).hexdigest()[:16],
                str(row['meaning'] or ''),
                str(row['why_remembered'] or ''),
                int(row['importance'] or 5),
                int(bool(row['pinned'])),
                ev_id,
                sc,
                (ev.get('updated_at') or '') if ev else '',
            ])[:16]
            ref, quote = latest_user_evidence.get(ev_id, ('', None))
            memories.append({
                'id': mid,
                'title': str(row['title'] or mid),
                'body': str(row['body'] or ''),
                'created': str(row['created'] or ''),
                'last_active': str(row['last_active'] or ''),
                'type': str(row['type'] or ''),
                'bucket': str(row['bucket'] or ''),
                'importance': int(row['importance'] or 5),
                'pinned': bool(row['pinned']),
                'locked': mid in locked,
                'links': sorted(links.get(mid, ())),
                'meaning': str(row['meaning'] or ''),
                'why_remembered': str(row['why_remembered'] or ''),
                'event_id': ev_id,
                'candidate_links': (ev or {}).get('candidate_links', []),
                'event_status': str(ev.get('status') or '') if ev else '',
                'event_first_at': (ev or {}).get('first_at') or '',
                'event_title': str(ev.get('title') or '') if ev else '',
                'event_story': str(ev.get('story') or '') if ev else '',
                'stage_count': sc,
                'deliveries': int(act.get('delivery_count') or 0),
                'distinct_days': int(act.get('distinct_days') or 0),
                'chat_refs': sorted(chat_refs)[:6],
                'source_chat_id': stage_chat.get((ev or {}).get('source_stage'), (0, None))[1],
                'ending_evidence': {ref: quote} if isinstance(quote, str) and quote.strip() and not contains_secret(quote) else {},
                'fingerprint': fp,
            })
        return memories


def _dream_chat_evidence(db, tables, *, memory_id=None, event_id=None):
    """Resolve saved chat citations (not inferred evidence); direct refresh selects only its subjects."""
    from veil.brain.learned_evidence import SOURCE_REF

    refs, latest, stage_chat = {}, {}, {}
    if 'event_ledger' in tables:
        filter_sql = " AND (memory_id=? OR event_id=?)" if memory_id is not None else ""
        for event, memory, raw in db.execute(
                "SELECT event_id,memory_id,payload_json FROM event_ledger WHERE kind='stage-evidence'"
                + filter_sql + " ORDER BY ledger_seq DESC,id DESC LIMIT 1000",
                (memory_id, event_id) if filter_sql else ()):
            try:
                item = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(item, dict) or item.get('kind') != 'chat' or item.get('role') != 'user':
                continue
            cid = item.get('message_id') or item.get('id')
            if not isinstance(cid, str) or not SOURCE_REF.fullmatch(f'chat:{cid}'):
                continue
            ref, stage, text = f'chat:{cid}', item.get('stage_id'), item.get('text')
            if isinstance(stage, str) and isinstance(text, str):
                size = len(text.strip())
                if size > stage_chat.get(stage, (0, None))[0]:
                    stage_chat[stage] = (size, cid)
            if memory:
                refs.setdefault(memory, set()).add(ref)
            if event:
                refs.setdefault('ev:' + event, set()).add(ref)
                if isinstance(text, str) and text.strip():
                    latest.setdefault(event, (ref, text))
    if 'sources' in tables:
        filter_sql = ' AND memory_id=?' if memory_id is not None else ''
        for memory, raw_ref in db.execute(
                "SELECT memory_id,ref FROM sources WHERE kind='chat'" + filter_sql + " LIMIT 2000",
                (memory_id,) if filter_sql else ()):
            raw_ref = str(raw_ref or '').strip()
            ref = raw_ref if raw_ref.startswith('chat:') else f'chat:{raw_ref}'
            if raw_ref and SOURCE_REF.fullmatch(ref):
                refs.setdefault(memory, set()).add(ref)
    return refs, latest, stage_chat
