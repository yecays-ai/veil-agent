"""Read-only views and structured queries over the authoritative Brain SQLite store.

Read-only; no Markdown, embeddings.db or events.jsonl is needed here.
Depends only on storage/primitives, storage/brain_events, and content_safety.
"""
from __future__ import annotations

from collections import Counter
from heapq import nlargest
import json
from pathlib import Path
import re
import sqlite3

from veil.brain.content_safety import contains_secret
from veil.brain.storage.brain_events import CHAT_STAGES, STAGE_EVIDENCE, chat_revisions, event_columns, read_event, read_ledger
from veil.brain.storage.primitives import (
    ACTIVE_MEMORY_SQL, LIVE_CARD_SQL, LOOKUP_TYPES, SOURCE_REF, aware_record_time, created_key,
    current_event_sql, json_fingerprint, json_load as _json, memory_edit_revision, parse_frontmatter,
    public_memory_visible, sha256_hex, table_fingerprints,
)

RAW_MARKDOWN_SQL = "CASE WHEN typeof(raw_markdown)='blob' THEN CAST(raw_markdown AS TEXT) || body ELSE raw_markdown END"


def connect_readonly(db_path, *, timeout=5.0, row_factory=sqlite3.Row):
    conn = sqlite3.connect(f'{Path(db_path).resolve().as_uri()}?mode=ro', uri=True, timeout=timeout)
    conn.row_factory = row_factory
    return conn


def model_recall_rows(connection, fields, tail='', params=(), *, legacy_reader=False):
    def select(visible):
        return connection.execute(f"SELECT {fields} FROM memories m WHERE {visible} "
                                  "AND COALESCE(m.type,'') NOT IN ('letter','plan','i','feel')" + tail, params)

    try:
        return select(ACTIVE_MEMORY_SQL)
    except sqlite3.OperationalError as exc:
        if not legacy_reader or str(exc).casefold() != 'no such table: delete_requests':
            raise
        return select(LIVE_CARD_SQL)


def header_value(value):
    return json.dumps(value) if isinstance(value, str) and value.splitlines() != [value] else value


def native_header(key, title, kind, created, importance, pinned, why, meaning):
    fields = (('id', key), ('title', title), ('type', kind), ('created', created),
              ('importance', importance), ('pinned', 'true' if pinned else ''),
              ('why_remembered', why), ('meaning', meaning))
    return '---\n' + ''.join(f'{k}: {header_value(v)}\n' for k, v in fields if v not in (None, '')) + '---\n'


def raw_markdown(row):
    stored, body = row['raw_markdown'], row['body']
    if stored == b'':
        return native_header(*(row[k] for k in ('id', 'title', 'type', 'created', 'importance', 'pinned', 'why_remembered', 'meaning'))) + body
    return stored.decode('utf-8') + body if isinstance(stored, bytes) else stored


def event_choice_sql(db, fields, condition, *, cols=None, has_meta=True, include_retired=False):
    event = event_columns(db, cols, has_meta=has_meta)
    has_payload = cols is None or 'payload_json' in cols
    reason = "json_extract(payload_json,'$.closed_reason')" if has_payload else 'NULL'
    active = current_event_sql(event('status'), reason)
    if has_payload:
        active = f"CASE WHEN json_valid(payload_json) THEN ({active}) ELSE 0 END"
    order = f"({active}) DESC," if include_retired else ''
    return (f"SELECT {','.join(event(k) for k in fields)} FROM events WHERE {condition}"
            + ('' if include_retired else f" AND ({active})")
            + f" ORDER BY {order}julianday({event('last_at')}) DESC,event_id")


def linked_events(db, ids=None, *fields, cols=None, has_meta=True, include_retired=False):
    condition, args = ('memory_id IS NOT NULL', ()) if ids is None else (
        'memory_id IN (SELECT value FROM json_each(?))', (json.dumps(list(ids)),))
    result = {}
    sql = event_choice_sql(db, ('memory_id', 'event_id', *fields), condition,
                           cols=cols, has_meta=has_meta, include_retired=include_retired)
    for row in db.execute(sql, args):
        result.setdefault(row[0], row[1:])
    return result


def memory_story(connection, memory_id):
    try:
        return linked_events(connection, (memory_id,), 'story').get(memory_id)
    except sqlite3.OperationalError as exc:
        if not str(exc).startswith(('no such column:', 'no such table:')):
            raise
        return None


def stage_reasons(connection, event_ids):
    if not event_ids:
        return {}
    why = stage_reason_sql(connection, 'p.value')
    return {eid: val for eid, val in connection.execute(f'SELECT p.value,{why} FROM json_each(?) p', (json.dumps(list(event_ids)),)) if val}


def stage_reason_sql(connection, event_id):
    if not {'state', 'ord', 'payload_json'} <= {r[1] for r in connection.execute('PRAGMA table_info(event_stages)')}:
        return 'NULL'

    def stage_why(raw):
        p = _json(raw, {})
        why = p.get('why') if isinstance(p, dict) else None
        return why.strip() if isinstance(why, str) else ''

    connection.create_function('stage_why', 1, stage_why, deterministic=True)
    return (f"(SELECT stage_why(payload_json) FROM event_stages WHERE event_id={event_id} AND state='committed' "
            "AND stage_why(payload_json) NOT IN ('','经历整理','经历整理：按后来的变化重写') ORDER BY ord,stage_id LIMIT 1)")


def continuations_sql(db, *, has_meta=True):
    if has_meta and db.execute("SELECT 1 FROM meta WHERE key='continuations_v1'").fetchone():
        return "SELECT memory_id,target_id,ord FROM relations WHERE type='continuation'"
    return ("SELECT s.memory_id,j.value AS target_id,j.key AS ord FROM sidecar_state s "
            "JOIN json_each(CASE WHEN json_valid(s.links_json) THEN "
            "CASE WHEN json_type(s.links_json)='array' THEN s.links_json END END) j WHERE j.type='text'")


def nearby_continuations(db, *, has_meta=True):
    return (f"WITH wanted AS (SELECT value FROM json_each(?)), "
            f"edges AS NOT MATERIALIZED ({continuations_sql(db, has_meta=has_meta)}) "
            "SELECT * FROM edges WHERE memory_id IN wanted UNION ALL "
            "SELECT * FROM edges WHERE target_id IN wanted AND memory_id NOT IN wanted")


def continuation_targets(db, *, has_meta=True):
    return f"(SELECT json_group_array(target_id) FROM (SELECT target_id FROM ({continuations_sql(db, has_meta=has_meta)}) WHERE memory_id=s.memory_id ORDER BY ord))"


def _as_number(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _experience_sources(conn, tables, memory_ids=None):
    """Merged copies retain their original stage IDs even after ownership moves."""
    if not {'events', 'event_stages', 'event_ledger'} <= tables:
        return {}
    ids = dict(conn.execute(f"""
        SELECT event_id,memory_id FROM events WHERE memory_id IS NOT NULL
          AND (?1 IS NULL OR memory_id IN (SELECT value FROM json_each(?1)))
          AND (status='merged' OR ({current_event_sql()}))
    """, (None if memory_ids is None else json.dumps(memory_ids),)))
    if not ids:
        return {}
    stages = conn.execute(f"""
        SELECT event_id,max(coalesce(json_extract(payload_json,'$.saved_at'),at))
        FROM ({CHAT_STAGES}) WHERE event_id IN (SELECT value FROM json_each(:ids)) GROUP BY event_id
    """, {"ids": json.dumps(list(ids)), "recover": False})
    sources = {ids[eid]: {'time': stamp, 'via': 'experience'} for eid, stamp in stages}
    for eid, row in chat_revisions(conn, ids).items():
        if row.get('state') == 'done' and (row.get('source_key') or '').startswith('chat:'):
            mid = ids[eid]
            if (row.get('at') or '') >= (sources.get(mid, {}).get('time') or ''):
                sources[mid] = {'time': row.get('at'), 'via': 'experience-rewrite'}
    return sources


def _source_channel(edited, after, sources):
    if edited and not after:
        return 'lan'
    if any(isinstance(r, dict) and r.get('via') in ('experience', 'experience-rewrite') for r in sources):
        return 'experience'
    return 'chat'


def retired_card_versions(db, mid):
    rows = db.execute("""
            SELECT json_extract(payload_json,'$.version_seq'),json_extract(payload_json,'$.rollback_seq')
            FROM event_ledger WHERE kind='event-revision' AND memory_id=? AND event_id IS NULL
              AND json_extract(payload_json,'$.state')='superseded'
            """, (mid,)).fetchall()
    return {v for v, _ in rows if v is not None}, {r for _, r in rows if r is not None}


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

    def recall_stories(self, ids):
        cols = {r[1] for r in self.connection.execute("PRAGMA table_info(events)")}
        if not ids or not cols:
            return {}
        owners = linked_events(self.connection, ids, "story", cols=cols)
        return {key: story for key, (_, story) in owners.items() if story}

    def recall_index_rows(self) -> sqlite3.Cursor:
        return model_recall_rows(self.connection, 'm.id,m.created,m.importance,m.title,m.body_sha256', legacy_reader=True)

    def recall_content(self, ids: list[str], *, verify_revision: bool = False) -> sqlite3.Cursor:
        fields = 'm.id,m.title,m.body,m.body_sha256' if verify_revision else 'm.id,m.body'
        return model_recall_rows(self.connection, fields, ' AND m.id IN (SELECT value FROM json_each(?))',
                                 (json.dumps(ids),), legacy_reader=True)

    def opening_rows(self, limit=8):
        rows = model_recall_rows(self.connection, 'id,title,name',
                                 ' ORDER BY pinned DESC, importance DESC, created DESC LIMIT ?', (int(limit),))
        return [{'id': r['id'], 'title': r['title'] or r['name'] or r['id']} for r in rows]

    def pending_delete_requests(self):
        return [_json(r[0], {}) for r in self.connection.execute(
            "SELECT raw_json FROM delete_requests WHERE status='pending' AND request_id NOT LIKE 'confirmed:%' ORDER BY created_at")]

    def tombstoned(self, memory_id):
        return self.connection.execute('SELECT 1 FROM tombstones WHERE memory_id=?', (memory_id,)).fetchone() is not None

    def restore_tombstones(self):
        db = self.connection
        row = db.execute("SELECT value FROM meta WHERE key='digest'").fetchone()
        recorded = _json(row[0], {}) if row and isinstance(row[0], str) else {}
        if not isinstance(recorded, dict) or recorded.get('tombstones') != table_fingerprints(db, ('tombstones',))['tombstones']:
            raise sqlite3.DatabaseError('Permanent memory deletions do not match the Brain integrity record')
        return db.execute('SELECT memory_id,deleted_at,reason_hash FROM tombstones')

    def confirmed_delete_pending(self, memory_id):
        return self.connection.execute("SELECT 1 FROM delete_requests WHERE request_id=? AND status='pending'", ('confirmed:' + memory_id,)).fetchone() is not None

    def title(self, memory_id):
        row = self.connection.execute("SELECT COALESCE(NULLIF(title,''),name) FROM memories WHERE id=?", (memory_id,)).fetchone()
        return row[0] if row else None

    def body(self, memory_id):
        row = self.connection.execute('SELECT body FROM memories WHERE id=?', (memory_id,)).fetchone()
        return row[0] if row else None

    def memory(self, memory_id):
        row = self.memories((memory_id,)).get(memory_id)
        if row:
            row['delete_pending'] = bool(row['delete_pending'])
        return row

    def memories(self, ids, *, visibility_only=False):
        ids = tuple(dict.fromkeys(ids))
        if not ids:
            return {}
        if visibility_only:
            fields = 'm.id,m.is_deleted,m.is_tombstone,m.bucket,m.type,m.title,m.name,m.created,m.is_hidden,m.dont_surface'
        else:
            fields = 'm.*,coalesce((SELECT locked FROM sidecar_state WHERE memory_id=m.id),0) AS locked'
        has_del = self.connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='delete_requests'").fetchone()
        pending = "EXISTS(SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status='pending')" if has_del else '0'
        rows = self.connection.execute(f'SELECT {fields}, {pending} AS delete_pending FROM memories m '
                                       'WHERE m.id IN (SELECT value FROM json_each(?))', (json.dumps(ids),))
        return {r['id']: dict(r) for r in rows}

    def recently_created(self, since, limit=8):
        floor = created_key(since.isoformat())
        rows = self.connection.execute('SELECT id,created FROM memories WHERE NOT is_deleted AND NOT is_tombstone')
        dated = ((created_key(created), key) for key, created in rows)
        recent = ((stamp, key) for stamp, key in dated if stamp[0] == 0 and stamp >= floor)
        return [key for _, key in nlargest(limit, recent)]

    def experience_own_saves(self, since, *, events):
        self.connection.execute('BEGIN')
        times = {}
        if events:
            for key, val in self.connection.execute(
                f"SELECT memory_id, json_extract(payload_json, '$.last_saved_at') FROM events WHERE memory_id IS NOT NULL AND json_valid(payload_json) AND {current_event_sql()}"
            ):
                if (stamp := aware_record_time(val)) is not None and stamp >= times.get(key, since):
                    times[key] = stamp
        for key, encoded in self.connection.execute("SELECT memory_id,sources_json FROM sidecar_state WHERE COALESCE(merged_into,'')=''"):
            for src in _json(encoded, []):
                if isinstance(src, dict) and src.get('via') in ('hold', 'rewrite') and (stamp := aware_record_time(src.get('time'))) is not None and stamp >= times.get(key, since):
                    times[key] = stamp
        ordered = sorted(times, key=lambda k: (times[k], k), reverse=True)
        return ordered + [k for k in self.recently_created(since) if k not in times]

    def experience_candidates(self, keys, *, events):
        values, active = ','.join('?' for _ in keys), current_event_sql()
        event_join = (f"LEFT JOIN events e ON e.event_id=(SELECT event_id FROM events WHERE memory_id=m.id AND status IS NOT 'merged' "
                      f"ORDER BY ({active}) DESC,julianday(last_at) DESC,event_id LIMIT 1)") if events else ''
        event = 'e.event_id,e.status AS event_status,e.payload_json AS event_json,e.story AS event_story' if events else 'NULL AS event_id'
        return {r['id']: dict(r) for r in self.connection.execute(
            "SELECT m.id,m.title,m.name,m.body,m.bucket,m.type,m.is_deleted,m.is_tombstone,s.lan_edited,s.locked,"
            "(SELECT COUNT(*) FROM versions v WHERE v.memory_id=m.id) AS versions,"
            "EXISTS(SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status='pending') AS delete_pending,"
            f"{event} FROM memories m LEFT JOIN sidecar_state s ON s.memory_id=m.id {event_join} WHERE m.id IN ({values})", keys)}

    def raw(self, memory_id):
        return raw_markdown(row) if (row := self.memory(memory_id)) else None

    @staticmethod
    def _sidecar(row):
        return {'locked': bool(row and row['locked']), 'links': _json(row['continuations'], []) if row else [],
                'sources': _json(row['sources_json'], []) if row else [], 'lan_edited': row['lan_edited'] if row else None,
                'peter_after_lan': row['peter_after_lan'] if row else None, 'merged_into': row['merged_into'] if row else None}

    def experience_links(self, ids, *, chains=False):
        sql = (f"SELECT e.memory_id,e.target_id FROM ({nearby_continuations(self.connection)}) e "
               "LEFT JOIN sidecar_state a ON a.memory_id=e.memory_id LEFT JOIN sidecar_state b ON b.memory_id=e.target_id "
               "WHERE coalesce(a.merged_into,'')='' AND coalesce(b.merged_into,'')='' AND e.memory_id!='' AND e.target_id!='' AND e.memory_id!=e.target_id")

        def read(keys):
            out = {k: set() for k in keys}
            for a, b in self.connection.execute(sql, (json.dumps(list(out)),)):
                if a in out:
                    out[a].add(b)
                if b in out:
                    out[b].add(a)
            return out

        links = read(ids)
        if not chains:
            return links
        frontiers, visited, orders = {r: [r] for r in links}, {r: {r} for r in links}, {r: [r] for r in links}
        while frontiers:
            if missing := list(dict.fromkeys(n for nodes in frontiers.values() for n in nodes if n not in links)):
                links.update(read(missing))
            nxt_map = {}
            for root, nodes in frontiers.items():
                if len(orders[root]) >= 12:
                    continue
                nxt = []
                for node in nodes:
                    for other in sorted(links.get(node, ())):
                        if other not in visited[root] and len(visited[root]) < 12:
                            visited[root].add(other)
                            orders[root].append(other)
                            nxt.append(other)
                if nxt:
                    nxt_map[root] = nxt
            frontiers = nxt_map
        return orders

    def state(self, memory_id):
        links = continuation_targets(self.connection)
        return self._sidecar(self.connection.execute(f'SELECT s.*, {links} AS continuations FROM sidecar_state s WHERE memory_id=?', (memory_id,)).fetchone())

    def versions(self, memory_id):
        return [{'seq': r['seq'], 'time': r['time'], 'operation_reason': r['operation_reason'],
                 'why_remembered': r['why_remembered'], 'fields': _json(r['fields_json'], []),
                 'old_content': r['old_content'], 'old_sha256': r['old_sha256']}
                for r in self.connection.execute('SELECT * FROM versions WHERE memory_id=? ORDER BY seq DESC', (memory_id,))]

    def model_versions(self, memory_id):
        """The owner retains all snapshots. The model must not see a withdrawn draft via history."""
        rows = self.versions(memory_id)
        if not rows:
            return []
        hidden = set()
        for raw, in self.connection.execute("SELECT payload_json FROM events WHERE memory_id=?", (memory_id,)):
            hidden.update(_json(raw, {}).get('withdrawn_versions', ()))
        retired, rollbacks = retired_card_versions(self.connection, memory_id)
        if not retired:
            return [r for r in rows if r['seq'] not in hidden]
        discarded, previous = set(), None
        for row in reversed(rows):
            # A version stores the text BEFORE the operation, including intervening metadata edits.
            if previous in retired or row['seq'] in rollbacks:
                discarded.add(parse_frontmatter(row['old_content'])[1])
            if 'body' in row['fields']:
                previous = row['seq']
        return [r for r in rows if r['seq'] not in hidden and parse_frontmatter(r['old_content'])[1] not in discarded]

    def event_versions(self, event_id, memory_id):
        old = read_ledger(self.connection, 'event-version', event_id=event_id)
        current = [{'at': e['time'], ('old_story' if 'story' in e['fields'] else 'old_content'): parse_frontmatter(e['old_content'])[1]}
                   for e in (reversed(self.versions(memory_id)) if memory_id else ())
                   if f'event:{event_id}' in e['fields'] and isinstance(e['old_content'], str)]
        canonical = {(e['at'], e.get('old_story')) for e in current}
        return sorted([*(e for e in old if (e.get('at'), e.get('old_story')) not in canonical), *current], key=lambda e: str(e.get('at') or ''))

    def pinned_ids(self):
        return [r[0] for r in self.connection.execute('SELECT id FROM memories WHERE pinned=1 AND is_deleted=0 AND is_tombstone=0')]

    def catalog_snapshot(self):
        self.connection.create_function('native_header', 8, native_header, deterministic=True)
        records = {k: (title or k, created, size) for k, title, created, size in self.connection.execute(
            "SELECT m.id,COALESCE(NULLIF(m.title,''),m.name),m.created,"
            "CASE WHEN raw_markdown=x'' THEN LENGTH(CAST(native_header(id,title,type,created,importance,pinned,why_remembered,meaning) AS BLOB)) "
            "ELSE LENGTH(CAST(raw_markdown AS BLOB)) END + CASE WHEN typeof(raw_markdown)='blob' THEN LENGTH(CAST(body AS BLOB)) ELSE 0 END "
            f"FROM memories m WHERE {ACTIVE_MEMORY_SQL} AND NOT m.is_hidden "
            "AND LOWER(COALESCE(NULLIF(m.type,''),m.bucket)) IN (?,?,?,?)", LOOKUP_TYPES)}
        events = self.connection.execute("SELECT COUNT(DISTINCT memory_id) FROM events WHERE status IS NULL OR status!='merged'").fetchone()[0]
        archived = self.connection.execute("SELECT COUNT(*) FROM memories WHERE bucket='archive' AND NOT is_tombstone AND NOT is_deleted").fetchone()[0]
        return records, (events, archived)

    def panel_entries(self, limit=100, *, active_only=False):
        visible = ACTIVE_MEMORY_SQL if active_only else 'm.is_tombstone=0 AND m.is_deleted=0'
        rows = self.connection.execute(
            'SELECT m.id, m.title, m.name, m.created, m.importance, m.bucket, m.type, m.is_hidden, m.is_tombstone, m.is_deleted, '
            's.locked, s.merged_into, EXISTS(SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status=\'pending\') AS delete_pending, '
            '(SELECT COUNT(*) FROM versions v WHERE v.memory_id=m.id) AS versions '
            f'FROM memories m LEFT JOIN sidecar_state s ON s.memory_id=m.id WHERE {visible} '
            'ORDER BY m.created DESC LIMIT ?', (limit,)).fetchall()
        return [{'memory_id': r['id'], 'title': r['title'] or r['name'] or r['id'], 'time': r['created'],
                 'importance': r['importance'], 'bucket': r['bucket'], 'type': r['type'], 'is_hidden': bool(r['is_hidden']),
                 'locked': bool(r['locked']), 'merged_into': r['merged_into'], 'delete_pending': bool(r['delete_pending']),
                 'versions': r['versions']} for r in rows]

    def vector_rows(self, ids=None):
        query = 'SELECT memory_id,vector FROM vectors' + (' WHERE memory_id IN (SELECT value FROM json_each(?))' if ids is not None else '')
        args = (json.dumps(tuple(ids)),) if ids is not None else ()
        for key, blob in self.connection.execute(query, args):
            if blob:
                try:
                    yield key, memoryview(blob).cast('f')
                except TypeError as exc:
                    raise ValueError('invalid embedded vector') from exc

    def embedding_model(self):
        try:
            row = self.connection.execute("SELECT value FROM meta WHERE key='embedding_model'").fetchone()
        except sqlite3.OperationalError:
            return ''
        return str((row[0] if row else '') or '').strip()

    def recall_ownership(self, ids):
        reason_sql = "json_extract(e.payload_json,'$.closed_reason')"
        if not ids:
            return {}
        # Primary events take precedence. A shared source has no single narrative.
        rows = self.connection.execute(f"""
            WITH wanted(key) AS (SELECT value FROM json_each(?)),
            claims(event_id,key) AS (
                SELECT event_id,memory_id FROM events WHERE memory_id IN wanted UNION
                SELECT e.event_id,s.value FROM events e, json_each(CASE WHEN json_valid(e.payload_json) THEN
                    CASE WHEN json_type(e.payload_json,'$.source_memory_ids')='array' THEN e.payload_json END END,'$.source_memory_ids') s
                WHERE s.type='text' AND s.value IN wanted)
            SELECT c.key, e.event_id, e.memory_id IS c.key AS is_primary, e.status IS 'closed' AS ended,
                   e.story_source='final-import' AND NULLIF(e.story,'') IS NOT NULL AS reviewed,
                   CASE WHEN e.memory_id=c.key OR e.story_source='final-import' THEN e.story END AS narrative
            FROM claims c JOIN events e ON e.event_id=c.event_id LEFT JOIN memories m ON m.id=e.memory_id
            WHERE CASE WHEN json_valid(e.payload_json) THEN ({current_event_sql('e.status', reason_sql)}) ELSE 0 END
                  AND (nullif(e.memory_id,'') IS NULL OR ({ACTIVE_MEMORY_SQL}))
            ORDER BY is_primary DESC, julianday(e.last_at) DESC, e.event_id
        """, (json.dumps(sorted(ids)),))
        claims = {}
        for row in rows:
            claims.setdefault(row['key'], []).append(row)
        result = {}
        for key, group in claims.items():
            first = group[0]
            primary = bool(first['is_primary'])
            unique = primary or len(group) == 1
            result[key] = {'event_id': first['event_id'] if unique else '', 'primary': primary,
                           'story': first['narrative'] if unique else None,
                           'cold': bool(first['ended']) if primary else all(r['ended'] for r in group),
                           'reviewed': first['event_id'] if unique and first['reviewed'] else ''}
        return result

    def related_memory_refs(self, key):
        src = self.connection.execute("SELECT related_events_json,payload_json FROM events WHERE memory_id=? AND status IS NOT 'merged' ORDER BY last_at DESC LIMIT 1", (key,)).fetchone()
        if src is None:
            return []
        payload = _json(src[1], {})
        event_ids = [eid for grp in (_json(src[0], []), payload.get('related_to') if isinstance(payload, dict) else None)
                     if isinstance(grp, list) for eid in grp if isinstance(eid, str) and eid]
        if not event_ids:
            return []
        rows = self.connection.execute(
            "SELECT m.id,m.title,m.is_deleted,m.is_tombstone,m.bucket,m.type,m.is_hidden,m.dont_surface,"
            "EXISTS(SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status='pending') AS delete_pending "
            "FROM json_each(?) ref JOIN events e ON e.event_id=ref.value JOIN memories m ON m.id=e.memory_id "
            "WHERE e.status IS NOT 'merged' AND m.id!=? GROUP BY m.id ORDER BY MIN(CAST(ref.key AS INTEGER))", (json.dumps(event_ids), key))
        return [{'memory_id': r['id'], 'title': (r['title'] or r['id'])[:80]} for r in map(dict, rows) if public_memory_visible(r) and not r['dont_surface']][:3]

    def event(self, event_id):
        if not self.connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
            return None
        return read_event(self.connection, event_id)


# ---------- Structured management-layer queries ----------

def memory_revision(db_path, memory_id, *, full=False):
    if db_path is None or not Path(db_path).is_file():
        return None
    with BrainRead(db_path) as reader:
        conn = reader.connection
        conn.execute('BEGIN DEFERRED')
        row = conn.execute('SELECT body, title, why_remembered FROM memories WHERE id=?', (memory_id,)).fetchone()
        if row is None:
            return None
        ev = memory_story(conn, memory_id)
        body = (ev[1] if ev else None) or row['body'] or ''
        return memory_edit_revision(body, row['title'], row['why_remembered']) if full else sha256_hex(body)


_LIBRARY_TITLE = "coalesce(nullif(m.title,''),nullif(m.name,''),m.id)"


def _library_filters(conn, tables, event_schema, params, status, kind, q_norm):
    terms = [c for c in (
        {'active': "m.bucket IS NOT 'archive'", 'archived': "m.bucket='archive'", 'locked': 's.locked',
         'pending_vector': "coalesce(nullif(m.vector_state,''),'ready')!='ready'"}.get(status),
        'm.pinned' if kind == 'pinned' else None,
        'channel(m.id,s.lan_edited,s.peter_after_lan,s.sources_json)=:source' if params['source'] != 'all' else None,
    ) if c]
    if q_norm or kind in ('event_link', 'fragment'):
        def selected(field):
            if 'events' not in tables:
                return 'NULL'
            sql = event_choice_sql(conn, (field,), 'memory_id=m.id', **event_schema)
            return f'({sql} LIMIT 1)'

        eid = selected('event_id')
        if kind == 'event_link':
            terms.append(f'{eid} IS NOT NULL')
        elif kind == 'fragment':
            conn.create_function('trimmed_length', 1, lambda v: len((v or '').strip()), deterministic=True)
            terms.extend(('NOT coalesce(m.pinned,0)', 'trimmed_length(m.why_remembered)=0', f'{eid} IS NULL', 'trimmed_length(m.body)<40'))
        if q_norm:
            def matches(title, why, body, mid):
                return q_norm in f"{title} {(why or '').strip()} {(body or '').strip()} {mid}".casefold()

            conn.create_function('trimmed', 1, lambda v: (v or '').strip(), deterministic=True)
            conn.create_function('matches', 4, matches, deterministic=True)
            why = f"coalesce(nullif(trimmed(m.why_remembered),''),{stage_reason_sql(conn, eid)})"
            terms.append(f"matches({_LIBRARY_TITLE},{why},coalesce(nullif({selected('story')},''),m.body),m.id)")
            if (anchor := re.search(r'[bcdegmopqruvxz0-9\u3400-\u4dbf\u4e00-\u9fff]{3}', q_norm)) and 'library_memories' in tables:
                params['anchor'] = '"' + anchor[0] + '"'
                terms.append("m.id IN (SELECT m.id FROM library_memories f JOIN memories m ON m.rowid=f.rowid WHERE library_memories MATCH :anchor "
                             "UNION SELECT e.memory_id FROM library_events f JOIN events e ON e.rowid=f.rowid WHERE library_events MATCH :anchor "
                             "UNION SELECT e.memory_id FROM library_event_stages f JOIN event_stages s ON s.rowid=f.rowid JOIN events e ON e.event_id=s.event_id WHERE library_event_stages MATCH :anchor)")
    return ''.join(' AND ' + t for t in terms)


def query_library(db_path, *, exact_id='', q='', status='active', kind='all',
                  source='all', sort='updated', limit=100, offset=0, recalled_counts=None):
    """Structured, filterable, sortable, paginated library query over brain.db."""
    if db_path is None or not Path(db_path).is_file():
        return {'items': [], 'total': 0, 'filtered': 0, 'source': 'unavailable'}
    recalled, q_norm = (recalled_counts if recalled_counts is not None else Counter()), (q or '').strip().casefold()
    with BrainRead(db_path) as reader:
        conn = reader.connection
        conn.execute('BEGIN DEFERRED')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        live = ' FROM memories m LEFT JOIN sidecar_state s ON s.memory_id=m.id WHERE m.is_tombstone=0 AND m.is_deleted=0'
        total = conn.execute('SELECT COUNT(*) FROM memories WHERE is_tombstone=0 AND is_deleted=0').fetchone()[0]
        params = dict(limit=limit, offset=offset, source=source)
        latest = "(SELECT MAX(time) FROM versions WHERE memory_id=m.id)" if 'versions' in tables else 'NULL'
        versions = "(SELECT COUNT(*) FROM versions WHERE memory_id=m.id)" if 'versions' in tables else '0'
        pending = "EXISTS(SELECT 1 FROM delete_requests WHERE memory_id=m.id AND status='pending')" if 'delete_requests' in tables else '0'
        confirmed = "EXISTS(SELECT 1 FROM delete_requests WHERE request_id='confirmed:'||m.id AND status='pending')" if 'delete_requests' in tables else '0'
        updated = (f"max(coalesce(m.created,''),coalesce({latest},''),"
                   "coalesce(CASE WHEN json_valid(s.sources_json) THEN CAST(json_extract(s.sources_json,'$[#-1].time') AS TEXT) END,''))")
        conn.create_function('recalled', 1, lambda mid: recalled[mid], deterministic=True)
        conn.create_function('importance_value', 1, _as_number, deterministic=True)
        event_schema = dict(cols={r[1] for r in conn.execute('PRAGMA table_info(events)')} if 'events' in tables else set(), has_meta='meta' in tables)

        def sources_for(mid, raw):
            sources = _json(raw, [])
            if not isinstance(sources, list):
                sources = []
            if extra := sources_by_id.get(mid):
                sources.append(extra)
            return sources

        sources_by_id = None
        if not exact_id and source != 'all':
            sources_by_id = _experience_sources(conn, tables)
            conn.create_function('channel', 4, lambda mid, edited, after, raw:
                                 _source_channel(edited, after, sources_for(mid, raw)), deterministic=True)
        if exact_id:
            ids, filtered = [exact_id], 1
        else:
            matched = live + _library_filters(conn, tables, event_schema, params, status, kind, q_norm)
            order = {'created': "coalesce(m.created,'') DESC", 'importance': f'importance_value(m.importance) DESC,{updated} DESC',
                     'recalled': f'recalled(m.id) DESC,{updated} DESC'}.get(sort, updated + ' DESC')
            found = conn.execute(f'SELECT m.id,count(*) OVER(){matched} ORDER BY {order},m.rowid LIMIT :limit OFFSET :offset', params).fetchall()
            ids = [r[0] for r in found]
            filtered = found[0][1] if found else (conn.execute('SELECT count(*)' + matched, params).fetchone()[0] if offset else 0)
        if not ids:
            return dict(items=[], total=total, filtered=filtered, offset=offset, limit=limit, source='brain.db')
        arg, in_page = json.dumps(ids), ' IN (SELECT value FROM json_each(?))'
        rows = conn.execute(
            f"SELECT m.id,m.title,m.name,m.created,m.type,m.bucket,m.importance,m.pinned,m.why_remembered,m.vector_state,m.body,m.body_sha256,"
            f"s.locked,s.sources_json,s.merged_into,s.lan_edited,s.peter_after_lan,{updated} AS updated,{versions} AS versions,{pending} AS pending,{confirmed} AS confirmed_delete"
            + live + ' AND m.id' + in_page, (arg,)).fetchall()
        by_id = {r['id']: r for r in rows}
        events = linked_events(conn, ids, 'title', 'story', **event_schema) if 'events' in tables else {}
        if sources_by_id is None:
            sources_by_id = _experience_sources(conn, tables, ids)
        reasons, links, back = stage_reasons(conn, [ev[0] for ev in events.values()]), {}, {}
        if rows:
            edges = nearby_continuations(conn, has_meta='meta' in tables)
            for mid, label, dest, dest_label in conn.execute(
                f"WITH adjacent AS ({edges}) SELECT m.id,{_LIBRARY_TITLE},d.id,coalesce(nullif(d.title,''),nullif(d.name,''),d.id) "
                "FROM adjacent a JOIN memories m ON m.id=a.memory_id JOIN memories d ON d.id=a.target_id "
                "WHERE NOT (m.is_deleted OR m.is_tombstone OR d.is_deleted OR d.is_tombstone) ORDER BY m.rowid,a.ord", (arg,)):
                if mid in by_id:
                    links.setdefault(mid, []).append({'memory_id': dest, 'title': dest_label})
                if dest in by_id:
                    back.setdefault(dest, []).append({'memory_id': mid, 'title': label})
        items = []
        for mid in ids:
            if (r := by_id.get(mid)) is None:
                continue
            eid, label, story = events.get(mid, (None, None, None))
            body, sources = story or r['body'] or '', sources_for(mid, r['sources_json'])
            items.append(dict(
                memory_id=mid, title=r['title'] or r['name'] or mid, created=r['created'] or '', updated_at=r['updated'],
                kind=r['type'] or '', bucket=r['bucket'] or 'dynamic', importance=r['importance'] if r['importance'] is not None else '',
                pinned=bool(r['pinned']), archived=r['bucket'] == 'archive', locked=bool(r['locked']),
                vector_state=r['vector_state'] or 'ready', merged_into=r['merged_into'],
                delete_pending=bool(r['pending']), confirmed_delete=bool(r['confirmed_delete']),
                lan_edited=r['lan_edited'], peter_after_lan=r['peter_after_lan'],
                why=(r['why_remembered'] or '').strip() or reasons.get(eid, ''), recalled=recalled[mid], version_count=r['versions'],
                source_channel=_source_channel(r['lan_edited'], r['peter_after_lan'], sources),
                event={'event_id': eid, 'title': label or eid} if eid else None, links=links.get(mid, []), continued_by=back.get(mid, []),
                sources=sources[-5:], body=body.strip(), body_exact=body,
                sha256=r['body_sha256'] if r['body_sha256'] and not story else sha256_hex(body),
                edit_revision=memory_edit_revision(body, r['title'], r['why_remembered']),
            ))
        return dict(items=items, total=total, filtered=len(items) if exact_id else filtered,
                    offset=0 if exact_id else offset, limit=1 if exact_id else limit, source='brain.db')


def version_snapshots(conn, *, since=None, ids=None, limit=None):
    """Pre-edit snapshots, newest first. Sequence breaks ties within one second."""
    cols = {row[1] for row in conn.execute('PRAGMA table_info(versions)')}
    key = 'version_id' if 'version_id' in cols else 'seq'
    text = 'content' if 'content' in cols else 'old_content'
    fields = 'fields_json' if 'fields_json' in cols else 'NULL'
    if ids is None:
        where, args = 'substr(time,1,10)>=?', (since,)
    else:
        where = ('rowid IN (SELECT v.rowid FROM json_each(?) m JOIN versions v ON v.rowid IN '
                 '(SELECT rowid FROM versions WHERE memory_id=m.value ORDER BY rowid DESC LIMIT ?))')
        args = (json.dumps(ids), limit)
    for row in conn.execute(f"""SELECT {key} AS version_id,memory_id,time,operation_reason,{text} AS raw,{fields} AS tags
                               FROM versions WHERE {where} ORDER BY rowid DESC""", args):
        meta, body = parse_frontmatter(row['raw'] or '')
        event = next((k[6:] for k in _json(row['tags'], []) if k.startswith('event:')), '')
        yield {'id': row['version_id'], 'memory_id': row['memory_id'], 'time': row['time'],
               'reason': row['operation_reason'], 'title': meta.get('title') or meta.get('name'), 'body': body, 'event_id': event}


def query_recent_activity(conn, tables, *, journal_limit=12, event_limit=6):
    journal = [dict(r) for r in conn.execute('SELECT time, operation, memory_id, detail_json, status FROM write_journal ORDER BY seq DESC LIMIT ?', (int(journal_limit),))] if 'write_journal' in tables else []
    ids = tuple(dict.fromkeys(jr['memory_id'] for jr in journal if jr['memory_id']))
    mem_bodies = ({r['id']: dict(r) for r in conn.execute('SELECT id, title, body, why_remembered FROM memories WHERE id IN (SELECT value FROM json_each(?))', (json.dumps(ids),))}
                  if ids and 'memories' in tables else {})
    ver_history = {}
    if ids and 'versions' in tables:
        for version in version_snapshots(conn, ids=ids, limit=journal_limit + 1):
            ver_history.setdefault(version['memory_id'], []).append(version)
    event_ledger = ([dict(r) for r in conn.execute(
        "SELECT at, kind, event_id, payload_json FROM event_ledger WHERE kind IN ('event-op','event-dream-report','event-update') ORDER BY id DESC LIMIT ?",
        (int(event_limit),))] if 'event_ledger' in tables else [])
    return journal, mem_bodies, ver_history, event_ledger


# ---------- Dream read snapshot ----------

def dream_version_fields(card, *, body_hash=None, updated_at=None):
    """Keep the saved fingerprint order. A story write changes the body and timestamp together."""
    return [card['id'], card['title'], body_hash, card['meaning'], card['why_remembered'],
            card['importance'], int(card['pinned']), card['event_id'], card['stage_count'], updated_at]


def read_dream_memories(db, memory_id=None, *, select=None):
    empty = lambda: select([], lambda *a, **kw: None) if select else []
    if db is None or not db.is_file():
        return empty()
    with BrainRead(db) as reader:
        conn = reader.connection
        conn.execute('BEGIN')
        ids = [memory_id] if isinstance(memory_id, str) else memory_id
        args = {'ids': json.dumps(list(ids))} if ids is not None else {}
        scope = ' IN (SELECT value FROM json_each(:ids))'
        rows = conn.execute(f"""
            WITH picked AS (
                SELECT memory_id,event_id,title,first_at,updated_at,status,story_source,payload_json,
                   row_number() OVER (PARTITION BY memory_id ORDER BY julianday(last_at) DESC,event_id) AS n
                FROM events WHERE memory_id IS NOT NULL AND status IS NOT 'merged' AND status IS NOT 'closed'{' AND memory_id' + scope if args else ''}
            ), stages AS (
                SELECT event_id,COUNT(*) AS n FROM event_stages WHERE state='committed'{' AND event_id IN (SELECT event_id FROM picked WHERE n=1)' if args else ''} GROUP BY event_id
            )
            SELECT m.id,m.title,CASE WHEN COALESCE(m.body_sha256,'')='' THEN m.body END AS unhashed,
                m.body_sha256,m.created,m.last_active,m.type,m.bucket,m.importance,m.pinned,m.meaning,m.why_remembered,
                e.event_id,e.status AS event_status,e.title AS event_title,e.first_at AS event_first_at,
                e.updated_at AS event_updated_at,e.payload_json AS ext,e.story_source,sc.n AS stage_count,s.locked
            FROM memories m LEFT JOIN picked e ON e.memory_id=m.id AND e.n=1
            LEFT JOIN stages sc ON sc.event_id=e.event_id LEFT JOIN sidecar_state s ON s.memory_id=m.id
            WHERE {ACTIVE_MEMORY_SQL}
                AND (e.event_id IS NOT NULL OR NOT EXISTS(SELECT 1 FROM events WHERE memory_id=m.id AND status='closed')){' AND m.id' + scope if args else ''}
            ORDER BY m.created DESC,m.id DESC""", args).fetchall()
        if not rows:
            return empty()
        links = reader.experience_links(r['id'] for r in rows)
        event_ids = [r['event_id'] for r in rows if r['event_id']]
        reasons = stage_reasons(conn, event_ids)
        revisions = chat_revisions(conn, event_ids, cards=[r['id'] for r in rows if not r['event_id']])
        user_chat_refs, latest_user_evidence, stage_chat = _dream_chat_evidence(
            conn, revisions, [r['id'] for r in rows], event_ids)
        memories = []
        for row in rows:
            mid, ev_id = row['id'], row['event_id'] or ''
            payload = json.loads(row['ext'] or '{}')
            revision = revisions.get(ev_id or ('memory', mid), {})
            quotes = ({} if revision else user_chat_refs.get(mid, {})) | user_chat_refs.get('ev:' + ev_id, {})
            why = str(row['why_remembered'] or reasons.get(ev_id) or '')
            through = payload.get('story_through_id')
            ref, quote = latest_user_evidence.get((ev_id, through), latest_user_evidence.get((ev_id, None), ('', None)))
            source_chat = stage_chat.get(through, (0, None))[1]
            revision_refs = ['chat:' + cid for cid in (revision.get('source') or {}).get('message_ids', []) if isinstance(cid, str)]
            quotes = dict.fromkeys(revision_refs) | quotes
            if row['story_source'] == 'tidy' or payload.get('story_pending'):
                source_chat = quote = None
            card = {key: str(row[key] or '') for key in (
                'id', 'title', 'created', 'last_active', 'type', 'bucket', 'meaning',
                'event_id', 'event_status', 'event_title', 'event_first_at')}
            if not payload.get('first_at_known', True):
                card['event_first_at'] = ''
            card.update({
                'importance': int(row['importance'] or 5), 'why_remembered': why,
                'pinned': bool(row['pinned']), 'locked': bool(row['locked']), 'links': sorted(links.get(mid, ())),
                'candidate_links': (payload.get('candidate_links') or []) if card['event_status'] == 'uncertain' else [],
                'stage_count': int(row['stage_count'] or 0),
                'chat_refs': sorted(quotes), 'chat_quotes': quotes,
                'source_chat_id': source_chat,
                'revision_at': revision.get('at'),
                'revision_ending': bool(revision and not revision.get('merged') and row['story_source'] == 'tidy' and not payload.get('story_pending')
                                        and revision.get('revision_id') == payload.get('revision_id')),
                'ending_evidence': {ref: quote} if isinstance(quote, str) and quote.strip() and not contains_secret(quote) else {},
            })
            body_hash = row['body_sha256'] or sha256_hex(row['unhashed'] or '')[:16]
            version = dream_version_fields(card, body_hash=body_hash, updated_at=row['event_updated_at'] or '')
            card['fingerprint'] = json_fingerprint(version)[:16]
            card['title'] = card['title'] or mid
            memories.append(card)

        def load(items):
            if not (lookup := {m['id']: m for m in items}):
                return
            pairs = {mid: it['event_id'] or None for mid, it in lookup.items()}
            for mid, body, story in conn.execute(
                'SELECT m.id,m.body,e.story FROM json_each(?) picked JOIN memories m ON m.id=picked.key LEFT JOIN events e ON e.event_id=picked.value',
                (json.dumps(pairs),)):
                lookup[mid].update(body=body or '', event_story=story or '')

        if select:
            return select(memories, load)
        load(memories)
        return memories


def user_stage_citations(rows, revisions, moved=None):
    """Yield only user messages newer than the story revision that replaced older evidence."""
    for event, memory, stage, raw, seq in rows:
        if moved:
            event = moved.get(stage, event)
        if event in revisions and seq <= revisions[event]['ledger_id']:
            continue
        item = _json(raw, {})
        if not isinstance(item, dict) or item.get('kind') != 'chat' or item.get('role') != 'user':
            continue
        cid = item.get('message_id') or item.get('id')
        if isinstance(cid, str) and SOURCE_REF.fullmatch(f'chat:{cid}'):
            yield event, memory, stage, cid, item.get('text')


def _dream_chat_evidence(db, revisions, memory_ids, event_ids):
    refs, latest, stage_chat = {}, {}, {}
    # A busy recent event must not evict another event's evidence from a batch.
    cards = json.dumps(memory_ids)
    stage_sql = f"""SELECT event_id,memory_id,stage_id,payload_json,id FROM {STAGE_EVIDENCE}
        WHERE memory_id IN (SELECT value FROM json_each(?)) OR event_id IN (SELECT value FROM json_each(?))
        ORDER BY ledger_seq DESC,id DESC"""
    rows = db.execute(stage_sql, (cards, json.dumps(event_ids)))
    for event, memory, stage, cid, text in user_stage_citations(rows, revisions):
        ref = f'chat:{cid}'
        if isinstance(stage, str) and isinstance(text, str) and len(text.strip()) > stage_chat.get(stage, (0, None))[0]:
            stage_chat[stage] = (len(text.strip()), cid)
        if memory:
            refs.setdefault(memory, {}).setdefault(ref, text)
        if event:
            refs.setdefault('ev:' + event, {}).setdefault(ref, text)
            if isinstance(text, str) and text.strip():
                latest.setdefault((event, stage), (ref, text))
    sql = "SELECT memory_id,ref FROM sources WHERE kind='chat' AND (status IS NULL OR status IN ('', 'active', 'verified'))"
    for memory, raw_ref in db.execute(sql + " AND memory_id IN (SELECT value FROM json_each(?))", (cards,)):
        raw_ref = str(raw_ref or '').strip()
        ref = raw_ref if raw_ref.startswith('chat:') else f'chat:{raw_ref}'
        if raw_ref and SOURCE_REF.fullmatch(ref):
            refs.setdefault(memory, {}).setdefault(ref, None)
    return refs, latest, stage_chat


def memory_edit_guards(db, ids):
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    rows = cursor.execute(
        "SELECT m.id, m.body, m.bucket, m.type, m.is_tombstone, m.is_deleted, s.locked, s.lan_edited, "
        "EXISTS(SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status='pending') AS delete_pending "
        "FROM memories m LEFT JOIN sidecar_state s ON s.memory_id=m.id "
        "WHERE m.id IN (SELECT value FROM json_each(?))", (json.dumps(list(ids)),))
    return {r[0]: dict(r) for r in rows}
