"""Read-only views of the authoritative Brain SQLite store.

Read-only; no Markdown, embeddings.db or events.jsonl is needed here.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from veil.brain.storage.brain_events import current_event_sql


def connect_readonly(db_path, *, timeout=5.0, row_factory=sqlite3.Row):
    uri = Path(db_path).resolve().as_uri()
    connection = sqlite3.connect(f'{uri}?mode=ro', uri=True, timeout=timeout)
    connection.row_factory = row_factory
    return connection


ACTIVE_BUCKETS = ('dynamic', 'permanent')
LOOKUP_TYPES = (*ACTIVE_BUCKETS, 'note', 'feel')


def model_recall_rows(connection, fields, tail='', params=()):
    query = (f'SELECT {fields} FROM memories m WHERE m.bucket IN (?,?) '
             "AND m.is_tombstone=0 AND m.is_deleted=0 "
             "AND COALESCE(m.type,'') NOT IN ('archived','letter','plan','i','feel')")
    try:
        return connection.execute(
            query + " AND NOT EXISTS(SELECT 1 FROM delete_requests d "
                    "WHERE d.memory_id=m.id AND d.status='pending')" + tail,
            (*ACTIVE_BUCKETS, *params))
    except sqlite3.OperationalError as exc:
        if 'no such table: delete_requests' not in str(exc).casefold():
            raise
        return connection.execute(query + tail, (*ACTIVE_BUCKETS, *params))


def recall_visible(row):
    """Shared lifecycle rule; explicit lookup additionally restricts hidden/type."""
    return bool(row and not row.get('is_deleted') and not row.get('is_tombstone')
                and not row.get('delete_pending') and row.get('bucket') in ACTIVE_BUCKETS
                and row.get('type') != 'archived')


# Legacy TEXT is the complete card; BLOB stores only its exact UTF-8 header.
RAW_MARKDOWN_SQL = "CASE WHEN typeof(raw_markdown)='blob' THEN CAST(raw_markdown AS TEXT) || body ELSE raw_markdown END"


def native_header(key, title, kind, created, importance, pinned, why, meaning):
    fields = [('id', key), ('title', title), ('type', kind), ('created', created),
              ('importance', importance), ('pinned', 'true' if pinned else ''),
              ('why_remembered', why), ('meaning', meaning)]
    return '---\n' + ''.join(
        f'{k}: {json.dumps(v) if isinstance(v, str) and v.splitlines() != [v] else v}\n'
        for k, v in fields if v not in (None, '')) + '---\n'


def raw_markdown(row):
    """Render native fields on demand; imported cards retain their original bytes."""
    stored, body = row['raw_markdown'], row['body']
    if stored == b'':
        return native_header(*(row[k] for k in ('id', 'title', 'type', 'created', 'importance',
                                                 'pinned', 'why_remembered', 'meaning'))) + body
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


def event_choice_sql(db, fields, condition, *, cols=None, has_meta=True, include_retired=False):
    """The primary event rule shared by lookups and the library's candidate query."""
    from veil.brain.storage.brain_events import event_columns
    event = event_columns(db, cols, has_meta=has_meta)
    reason = "json_extract(payload_json,'$.closed_reason')" if cols is None or 'payload_json' in cols else 'NULL'
    active = current_event_sql(event('status'), reason)
    order = f"({active}) DESC," if include_retired else ""
    return (f"SELECT {','.join(event(k) for k in fields)} FROM events WHERE {condition}"
            + ("" if include_retired else f" AND ({active})")
            + f" ORDER BY {order}julianday({event('last_at')}) DESC,event_id")


def linked_events(db, ids=None, field='event_id', *, cols=None, has_meta=True, include_retired=False):
    condition, args = ('memory_id IS NOT NULL', ()) if ids is None else (
        'memory_id IN (SELECT value FROM json_each(?))', (json.dumps(list(ids)),))
    query = event_choice_sql(db, ('memory_id', 'event_id', field), condition, cols=cols,
                             has_meta=has_meta, include_retired=include_retired)
    result = {}
    for mid, eid, value in db.execute(query, args):
        result.setdefault(mid, (eid, value))
    return result


def memory_story(connection, memory_id):
    try:
        return linked_events(connection, (memory_id,), 'story').get(memory_id)
    except sqlite3.OperationalError as exc:
        if not str(exc).startswith(('no such column:', 'no such table:')):
            raise
        return None


def stage_reasons(connection, event_ids):
    """The first subjective reason belongs to its current stage, not a copied card field."""
    if not event_ids:
        return {}
    why = stage_reason_sql(connection, 'p.value')
    return {eid: value for eid, value in connection.execute(
        f'SELECT p.value,{why} FROM json_each(?) p', (json.dumps(list(event_ids)),)) if value}


def stage_reason_sql(connection, event_id):
    if not {'state', 'ord', 'payload_json'} <= {
            row[1] for row in connection.execute('PRAGMA table_info(event_stages)')}:
        return 'NULL'
    def stage_why(raw):
        payload = _json(raw, {})
        why = payload.get('why') if isinstance(payload, dict) else None
        return why.strip() if isinstance(why, str) else ''

    # json_extract() on older SQLite can return only the prefix before a decoded NUL.
    connection.create_function('stage_why', 1, stage_why, deterministic=True)
    return f"""(SELECT stage_why(payload_json) FROM event_stages
               WHERE event_id={event_id} AND state='committed'
                 AND stage_why(payload_json) NOT IN ('','经历整理','经历整理：按后来的变化重写')
               ORDER BY ord,stage_id LIMIT 1)"""


def continuations_sql(db, *, has_meta=True):
    if has_meta and db.execute("SELECT 1 FROM meta WHERE key='continuations_v1'").fetchone():
        return "SELECT memory_id,target_id,ord FROM relations WHERE type='continuation'"
    # Read-only access to a database before startup migration.
    return ("SELECT s.memory_id,j.value AS target_id,j.key AS ord FROM sidecar_state s "
            "JOIN json_each(CASE WHEN json_valid(s.links_json) THEN "
            "CASE WHEN json_type(s.links_json)='array' THEN s.links_json END END) j WHERE j.type='text'")


def continuation_targets(db, *, has_meta=True):
    edges = continuations_sql(db, has_meta=has_meta)
    return f"(SELECT json_group_array(target_id) FROM (SELECT target_id FROM ({edges}) WHERE memory_id=s.memory_id ORDER BY ord))"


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

    def memory(self, memory_id):
        row = self.memories((memory_id,)).get(memory_id)
        if row:
            row['delete_pending'] = bool(row['delete_pending'])
        return row

    def memories(self, ids, *, visibility_only=False):
        ids = tuple(dict.fromkeys(ids))
        if not ids:
            return {}
        fields = ('m.id,m.is_deleted,m.is_tombstone,m.bucket,m.type,m.title,m.name,m.created,m.is_hidden,m.dont_surface'
                  if visibility_only else 'm.*')
        query = (f"SELECT {fields}, EXISTS(SELECT 1 FROM delete_requests d "
                 "WHERE d.memory_id=m.id AND d.status='pending') AS delete_pending "
                 "FROM memories m WHERE m.id IN (SELECT value FROM json_each(?))")
        try:
            rows = self.connection.execute(query, (json.dumps(ids),))
        except sqlite3.OperationalError as exc:
            if 'no such table: delete_requests' not in str(exc).casefold():
                raise
            rows = self.connection.execute(
                f"SELECT {fields},0 AS delete_pending FROM memories m WHERE m.id IN (SELECT value FROM json_each(?))",
                (json.dumps(ids),))
        return {row['id']: dict(row) for row in rows}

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
                    f"WHERE memory_id IS NOT NULL AND json_valid(payload_json) AND {current_event_sql()}"):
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
        from veil.brain.storage.brain_events import event_columns

        column = event_columns(self.connection) if events else None
        values = ','.join('?' for _ in keys)
        # A retired closed story blocks an ordinary-card fallback, but cannot outrank a current story.
        choice = event_choice_sql(self.connection, ('event_id',),
                                  f"memory_id=m.id AND {column('status')} IS NOT 'merged'",
                                  include_retired=True) if events else ''
        event_join = f"LEFT JOIN events e ON e.event_id=({choice} LIMIT 1)" if events else ''
        event = (f"e.event_id,{column('status','e.')} AS event_status,e.payload_json AS event_json,"
                 f"{column('story','e.')} AS event_story" if events else 'NULL AS event_id')
        return {row['id']: dict(row) for row in self.connection.execute(
            "SELECT m.id,m.title,m.name,m.body,m.bucket,m.type,m.is_deleted,m.is_tombstone,"
            "s.lan_edited,(SELECT COUNT(*) FROM versions v WHERE v.memory_id=m.id) AS versions,"
            "EXISTS(SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status='pending') AS delete_pending,"
            f"{event} FROM memories m LEFT JOIN sidecar_state s ON s.memory_id=m.id {event_join} "
            f"WHERE m.id IN ({values})", keys)}

    def raw(self, memory_id):
        row = self.memory(memory_id)
        return raw_markdown(row) if row else None

    @staticmethod
    def _sidecar(row):
        return {'locked': bool(row and row['locked']),
                'links': _json(row['continuations'], []) if row else [],
                'sources': _json(row['sources_json'], []) if row else [],
                'lan_edited': row['lan_edited'] if row else None,
                'peter_after_lan': row['peter_after_lan'] if row else None,
                'merged_into': row['merged_into'] if row else None}

    def sidecars(self):
        links = continuation_targets(self.connection)
        return {row['memory_id']: self._sidecar(row) for row in self.connection.execute(
            f'SELECT s.*, {links} AS continuations FROM sidecar_state s')}

    def experience_graph(self):
        rows = self.connection.execute("SELECT memory_id,merged_into,locked FROM sidecar_state "
                                       "WHERE locked OR coalesce(merged_into,'')!=''").fetchall()
        merged = {key for key, merge, _ in rows if merge}
        locked = {key for key, _, lock in rows if lock}
        graph = {}
        for key, target, _ in self.connection.execute(continuations_sql(self.connection)):
            if key and target and key != target and key not in merged and target not in merged:
                graph.setdefault(key, set()).add(target)
                graph.setdefault(target, set()).add(key)
        return graph, locked

    def state(self, memory_id):
        links = continuation_targets(self.connection)
        return self._sidecar(self.connection.execute(
            f'SELECT s.*, {links} AS continuations FROM sidecar_state s WHERE s.memory_id=?', (memory_id,)).fetchone())

    def versions(self, memory_id):
        return [{'seq': row['seq'], 'time': row['time'], 'operation_reason': row['operation_reason'],
                 'why_remembered': row['why_remembered'], 'fields': _json(row['fields_json'], []),
                 'old_content': row['old_content'], 'old_sha256': row['old_sha256']}
                for row in self.connection.execute(
                    'SELECT * FROM versions WHERE memory_id=? ORDER BY seq DESC', (memory_id,))]

    def event_versions(self, event_id, memory_id):
        from veil.brain.storage.brain_events import read_ledger
        from veil.brain.storage.veil_brain import parse_frontmatter
        old = read_ledger(self.connection, 'event-version', event_id=event_id)
        current = []
        for entry in reversed(self.versions(memory_id)) if memory_id else ():
            fields = entry['fields']
            if f'event:{event_id}' in fields and isinstance(entry['old_content'], str):
                field = 'old_story' if 'story' in fields else 'old_content'
                current.append({'at': entry['time'], field: parse_frontmatter(entry['old_content'])[1]})
        canonical = {(entry['at'], entry.get('old_story')) for entry in current}
        legacy = [entry for entry in old if (entry.get('at'), entry.get('old_story')) not in canonical]
        return sorted([*legacy, *current], key=lambda entry: str(entry.get('at') or ''))

    def pinned_ids(self):
        """IDs currently pinned; opening order uses this same column."""
        return [row[0] for row in self.connection.execute(
            'SELECT id FROM memories WHERE pinned=1 AND is_deleted=0 AND is_tombstone=0')]

    def catalog_snapshot(self):
        self.connection.create_function('native_header', 8, native_header, deterministic=True)
        records = {key: (title or key, created, size) for key, title, created, size in self.connection.execute(
            "SELECT m.id,COALESCE(NULLIF(m.title,''),m.name),m.created,"
            "CASE WHEN raw_markdown=x'' THEN LENGTH(CAST(native_header(id,title,type,created,importance,"
            "pinned,why_remembered,meaning) AS BLOB)) ELSE LENGTH(CAST(raw_markdown AS BLOB)) END "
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

    def vector_rows(self, ids=None):
        query = 'SELECT memory_id,vector FROM vectors'
        args = ()
        if ids is not None:
            query += ' WHERE memory_id IN (SELECT value FROM json_each(?))'
            args = (json.dumps(tuple(ids)),)
        for key, blob in self.connection.execute(query, args):
            if blob:
                try:
                    yield key, memoryview(blob).cast('f')
                except TypeError as exc:
                    raise ValueError('invalid embedded vector') from exc

    def all_vectors(self, ids=None):
        return {key: vector.tolist() for key, vector in self.vector_rows(ids)}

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

    def recall_ownership(self, ids, *, narratives=False):
        """Read only candidate claims; the final snapshot can include their current narratives."""
        from veil.brain.storage.brain_events import event_columns
        column = event_columns(self.connection)
        story, status, source, last = (column(key, 'e.')
                                       for key in ('story','status','story_source','last_at'))
        reason_sql = "json_extract(e.payload_json,'$.closed_reason')"
        owners, own, ended, active, reviewed = {}, {}, set(), set(), set()
        for row in self.connection.execute(f"""
            WITH wanted(key) AS (SELECT value FROM json_each(?)),
            claims(event_id,key) AS (
                SELECT event_id,memory_id FROM events WHERE memory_id IN wanted
                UNION SELECT e.event_id,s.value FROM events e,
                  json_each(e.payload_json,'$.source_memory_ids') s
                WHERE json_type(e.payload_json,'$.source_memory_ids')='array'
                  AND s.type='text' AND s.value IN wanted
            )
            SELECT c.event_id,c.key,e.memory_id,{status},
                   {reason_sql}, {source}, NULLIF({story},'') IS NOT NULL,
                   m.bucket,m.type,m.is_deleted,m.is_tombstone,
                   EXISTS(SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status='pending') AS delete_pending
            FROM claims c JOIN events e ON e.event_id=c.event_id
            LEFT JOIN memories m ON m.id=e.memory_id
            WHERE {current_event_sql(status, reason_sql)}
            ORDER BY julianday({last}) DESC, e.event_id
            """, (json.dumps(sorted(ids)),)) if ids else ():
            event, key, primary, status, reason, source, has_story = row[:7]
            if primary and not recall_visible(dict(row)):
                continue
            owners.setdefault(key, set()).add(event)
            if key == primary:
                own.setdefault(key, event)
            if status == 'closed' and reason == 'finished':
                ended.add(event)
            if status not in ('closed', 'merged'):
                active.add(event)
            if source == 'final-import' and has_story:
                reviewed.add(event)
        unique = {key: next(iter(events)) for key, events in owners.items() if len(events) == 1}
        unique.update(own)
        selected = {event for key, event in unique.items() if key in own or event in reviewed}
        stories = dict(self.connection.execute(
            f"SELECT event_id,{story} FROM events e WHERE event_id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(selected)),))) if narratives and selected else {}
        return {'unique': unique, 'owners': owners, 'own': own.keys(), 'reviewed': reviewed, 'stories': stories,
                'cold': {key for key, events in owners.items()
                         if own.get(key) in ended or (events & ended and not events & active)}}

    def related_memory_refs(self, key, is_public):
        event_ids = self._related_events_for_memory(key)
        if not event_ids:
            return []
        from veil.brain.storage.brain_events import event_columns

        column = event_columns(self.connection)
        targets = dict(self.connection.execute(
            f"SELECT event_id,memory_id FROM events WHERE {column('status')} IS NOT 'merged' "
            "AND event_id IN (SELECT value FROM json_each(?))", (json.dumps(event_ids),)))
        rows = self.memories((mid for mid in targets.values() if mid and mid != key), visibility_only=True)
        ids = dict.fromkeys(targets[eid] for eid in event_ids if eid in targets)
        return [{'memory_id': mid, 'title': (rows[mid].get('title') or mid)[:80]}
                for mid in ids if mid in rows and is_public(rows[mid]) and not rows[mid].get('dont_surface')][:3]

    def _related_events_for_memory(self, memory_id):
        from veil.brain.storage.brain_events import event_columns
        column = event_columns(self.connection)
        row = self.connection.execute(
            f"SELECT {column('related_events_json')}, payload_json FROM events WHERE memory_id=? "
            f"AND {column('status')} IS NOT 'merged' ORDER BY {column('last_at')} DESC LIMIT 1", (memory_id,),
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


def read_dream_memories(db, memory_id=None, *, select=None):
    """One read snapshot of the role's active memories and their original citations."""
    import hashlib
    from veil.brain.content_safety import contains_secret

    def fingerprint(fields):
        payload = json.dumps(fields, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
        return hashlib.sha256(payload.encode('ascii')).hexdigest()

    def empty():
        return select([], lambda *a, **kw: None) if select else []

    if db is None or not db.is_file():
        return empty()
    with BrainRead(db) as reader:
        conn = reader.connection
        conn.execute('BEGIN')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'memories' not in tables:
            return empty()
        from veil.brain.storage.brain_events import event_columns

        where, args = (' AND memory_id=:id', {'id': memory_id}) if memory_id is not None else ('', {})
        joins, ctes = [], []
        dreamable = ''
        if 'events' in tables:
            ev_cols = {row[1] for row in conn.execute('PRAGMA table_info(events)')}
            event = event_columns(conn, ev_cols, has_meta='meta' in tables)
            fields = ('title', 'first_at', 'updated_at', 'status')
            fields_sql = ','.join(f'{event(key)} AS {key}' for key in fields)
            ext = 'payload_json' if 'payload_json' in ev_cols else 'NULL'
            ctes.append(f"""picked AS (
                SELECT memory_id,event_id,{fields_sql},{ext} AS ext,
                row_number() OVER (PARTITION BY memory_id ORDER BY julianday({event('last_at')}) DESC,event_id) AS n
                FROM events WHERE memory_id IS NOT NULL AND {event('status')} IS NOT 'merged'
                AND {event('status')} IS NOT 'closed'{where})""")
            joins.append('LEFT JOIN picked e ON e.memory_id=m.id AND e.n=1')
            # An eligible sibling wins, but a card with only a closed story must not be reorganised.
            dreamable = (f" AND (e.event_id IS NOT NULL OR NOT EXISTS (SELECT 1 FROM events "
                         f"WHERE memory_id=m.id AND {event('status')}='closed'))")
            event_sql = ('e.event_id,e.status AS event_status,e.title AS event_title,'
                         'e.first_at AS event_first_at,e.updated_at AS event_updated_at,e.ext')
        else:
            event_sql = 'NULL AS event_id'
        stage_count = '0'
        if 'event_stages' in tables and joins:
            ctes.append("stages AS (SELECT event_id,COUNT(*) AS n FROM event_stages WHERE state='committed'" +
                        (" AND event_id=(SELECT event_id FROM picked WHERE n=1)" if args else "") +
                        " GROUP BY event_id)")
            joins.append('LEFT JOIN stages sc ON sc.event_id=e.event_id')
            stage_count = 'sc.n'
        activation = "0 AS delivery_count,0 AS distinct_days"
        if 'memory_activation' in tables:
            joins.append('LEFT JOIN memory_activation a ON a.memory_id=m.id')
            activation = 'a.delivery_count,a.distinct_days'
        rows = conn.execute(
            ('WITH ' + ','.join(ctes) + ' ' if ctes else '') +
            "SELECT m.id,m.title,CASE WHEN COALESCE(m.body_sha256,'')='' THEN m.body END AS unhashed,"
            "m.body_sha256,m.created,m.last_active,m.type,m.bucket,m.importance,m.pinned,m.meaning,m.why_remembered,"
            f"{event_sql},{stage_count} AS stage_count,{activation} FROM memories m {' '.join(joins)} "
            "WHERE m.is_tombstone=0 AND m.is_deleted=0 "
            "AND COALESCE(m.bucket,'')!='archive' AND COALESCE(m.type,'')!='archived'" +
            (" AND NOT EXISTS(SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status='pending')"
             if 'delete_requests' in tables else '') + dreamable +
            (' AND m.id=:id' if args else '') + ' ORDER BY m.created DESC,m.id DESC',
            args).fetchall()
        if not rows:
            return empty()
        links, locked = {}, set()
        if 'sidecar_state' in tables:
            if args:
                if reader.state(memory_id)['locked']:
                    locked.add(memory_id)
            else:
                links, locked = reader.experience_graph()

        reasons = stage_reasons(conn, [row['event_id'] for row in rows if row['event_id']])
        direct_event = rows[0]['event_id'] if args else None
        user_chat_refs, latest_user_evidence, stage_chat = _dream_chat_evidence(
            conn, tables, memory_id=memory_id, event_id=direct_event)

        memories = []
        for row in rows:
            mid = row['id']
            ev_id = row['event_id'] or ''
            status = row['event_status'] if ev_id else ''
            payload = json.loads(row['ext'] or '{}') if ev_id else {}
            sc = int(row['stage_count'] or 0)
            chat_refs = set(user_chat_refs.get(mid) or ())
            if ev_id:
                chat_refs.update(user_chat_refs.get('ev:' + ev_id) or ())
            why = str(row['why_remembered'] or reasons.get(ev_id) or '')
            fp = fingerprint([
                mid,
                str(row['title'] or ''),
                row['body_sha256'] or hashlib.sha256((row['unhashed'] or '').encode('utf-8')).hexdigest()[:16],
                str(row['meaning'] or ''),
                why,
                int(row['importance'] or 5),
                int(bool(row['pinned'])),
                ev_id,
                sc,
                (row['event_updated_at'] or '') if ev_id else '',
            ])[:16]
            ref, quote = latest_user_evidence.get(ev_id, ('', None))
            memories.append({
                'id': mid,
                'title': str(row['title'] or mid),
                'created': str(row['created'] or ''),
                'last_active': str(row['last_active'] or ''),
                'type': str(row['type'] or ''),
                'bucket': str(row['bucket'] or ''),
                'importance': int(row['importance'] or 5),
                'pinned': bool(row['pinned']),
                'locked': mid in locked,
                'links': sorted(links.get(mid, ())),
                'meaning': str(row['meaning'] or ''),
                'why_remembered': why,
                'event_id': ev_id,
                'candidate_links': (payload.get('candidate_links') or []) if status == 'uncertain' else [],
                'event_status': status or '',
                'event_first_at': (row['event_first_at'] or '') if ev_id and payload.get('first_at_known', True) else '',
                'event_title': str(row['event_title'] or '') if ev_id else '',
                'stage_count': sc,
                'deliveries': int(row['delivery_count'] or 0),
                'distinct_days': int(row['distinct_days'] or 0),
                'chat_refs': sorted(chat_refs)[:6],
                'source_chat_id': stage_chat.get(payload.get('story_through_id'), (0, None))[1] if not payload.get('story_pending') else None,
                'ending_evidence': {ref: quote} if isinstance(quote, str) and quote.strip() and not contains_secret(quote) else {},
                'fingerprint': fp,
            })
        def load(items, *, preview=False):
            lookup = {m['id']: m for m in items}
            if not lookup:
                return
            ids = (json.dumps(list(lookup)),)
            field = 'substr(body,1,200)' if preview else 'body'
            for mid, body in conn.execute(f'SELECT id,{field} FROM memories WHERE id IN (SELECT value FROM json_each(?))', ids):
                lookup[mid]['body'] = body or ''
                lookup[mid]['event_story'] = ''
            chosen = {m['event_id']: m for m in items if m['event_id']} if not preview else {}
            if chosen:
                for eid, story in conn.execute(f"SELECT event_id,{event('story')} FROM events WHERE event_id IN (SELECT value FROM json_each(?))",
                                               (json.dumps(list(chosen)),)):
                    chosen[eid]['event_story'] = story or ''

        if select:
            return select(memories, load)
        load(memories)
        return memories


def _dream_chat_evidence(db, tables, *, memory_id=None, event_id=None):
    """Resolve saved chat citations (not inferred evidence); direct refresh selects only its subjects."""
    from veil.brain.learned_evidence import SOURCE_REF
    from veil.brain.storage.brain_events import STAGE_EVIDENCE

    refs, latest, stage_chat = {}, {}, {}
    if 'event_ledger' in tables:
        filter_sql = " WHERE (memory_id=? OR event_id=?)" if memory_id is not None else ""
        for event, memory, stage, raw in db.execute(
                f"SELECT event_id,memory_id,stage_id,payload_json FROM {STAGE_EVIDENCE}"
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
            ref, text = f'chat:{cid}', item.get('text')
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
