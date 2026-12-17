"""P2-B read accessors: the same information the Ombre file/vault readers exposed, from brain.db.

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


def recall_visible(row):
    """Shared lifecycle rule; explicit lookup additionally restricts hidden/type."""
    return bool(row and not row.get('is_deleted') and not row.get('is_tombstone')
                and not row.get('delete_pending') and row.get('bucket') in ('dynamic', 'permanent')
                and row.get('type') != 'archived')


def record_wall_time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    for candidate in (s, s[:19], s[:10]):
        try:
            return datetime.fromisoformat(candidate).replace(tzinfo=None)
        except ValueError:
            continue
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

    def memories(self, ids):
        ids = tuple(dict.fromkeys(ids))
        if not ids:
            return {}
        marks = ','.join('?' for _ in ids)
        query = ("SELECT m.*, EXISTS(SELECT 1 FROM delete_requests d "
                 "WHERE d.memory_id=m.id AND d.status='pending') AS delete_pending "
                 f"FROM memories m WHERE m.id IN ({marks})")
        return {row['id']: dict(row) for row in self.connection.execute(query, ids)}

    def content(self, memory_id):
        row = self.memory(memory_id)
        return row['body'] if row else None

    def raw(self, memory_id):
        row = self.memory(memory_id)
        return row['raw_markdown'] if row else None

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

    def archived(self, limit=100):
        rows = self.connection.execute(
            "SELECT m.id, m.title, m.created, m.body, s.merged_into "
            "FROM memories m LEFT JOIN sidecar_state s ON s.memory_id=m.id "
            "WHERE m.bucket='archive' AND m.is_tombstone=0 AND m.is_deleted=0 "
            'ORDER BY m.created DESC LIMIT ?', (limit,)).fetchall()
        return [{'memory_id': row['id'], 'title': row['title'] or row['id'],
                 'created': row['created'], 'body': row['body'] or '',
                 'merged_into': row['merged_into']} for row in rows]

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
