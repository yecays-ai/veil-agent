"""P2-A: a Store facade that keeps the legacy ledger API while Brain is authoritative.

Only versions/sidecar ledgers are redirected; everything else delegates to the original Store.
This lets existing callers keep their code while Brain owns the durable record. Active only when
write_authority is on.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from veil.brain.storage import brain_events
from veil.brain.storage import brain_writer
from veil.brain.storage.brain_read import connect_readonly


class BrainStore:
    def __init__(self, base, role, db_path):
        self.base = base
        self.role = role
        self.db_path = Path(db_path)
        self.root = base.root
        self.freeze_path = Path(base.root) / role / 'brain-write-freeze'

    def __getattr__(self, name):
        return getattr(self.base, name)

    def _connect(self):
        connection = sqlite3.connect(str(self.db_path), timeout=30)
        brain_writer.ensure_schema(connection)
        brain_events.ensure_schema(connection)
        return connection

    def _read_connect(self):
        """Reads never write schema: a locked/read-only brain.db must degrade, not stop the chat."""
        return connect_readonly(self.db_path, timeout=30, row_factory=None)

    def append(self, path, row):
        from veil.brain.storage.brain_lock import write_lock
        with write_lock(self.base, self.role):
            return self._append(path, row)

    def _append(self, path, row):
        if self.freeze_path.exists():
            raise RuntimeError('memory writes are frozen for cutover')
        name = str(path).replace('\\', '/')
        if name == '%s/memory-versions.jsonl' % self.role:
            return self._append_version(row)
        if name == '%s/memory-sidecar.jsonl' % self.role:
            return self._append_sidecar(row)
        if name == '%s/delete-requests.jsonl' % self.role:
            connection = self._connect()
            try:
                raw = json.dumps(dict(row), ensure_ascii=False, sort_keys=True)
                connection.execute('INSERT INTO delete_requests(request_id,memory_id,reason,status,created_at,raw_json) '
                                   'VALUES(?,?,?,?,?,?) ON CONFLICT(request_id) DO UPDATE SET status=excluded.status, '
                                   'raw_json=excluded.raw_json',
                                   (row.get('request_id'), row.get('memory_id'), row.get('reason'),
                                    row.get('status'), row.get('created_at'), raw))
                connection.commit()
                brain_writer.refresh_digest(connection)
            finally:
                connection.close()
            return None
        if name == '%s/events.jsonl' % self.role:
            connection = self._connect()
            try:
                brain_events.upsert_event(connection, dict(row))
                brain_writer.refresh_digest(connection)
            finally:
                connection.close()
            return None
        if name == '%s/event-stages.jsonl' % self.role:
            connection = self._connect()
            try:
                brain_events.upsert_stage(connection, dict(row))
                brain_writer.refresh_digest(connection)
            finally:
                connection.close()
            return None
        kind = brain_events.ledger_kind(name, self.role)
        if kind is not None:
            connection = self._connect()
            try:
                brain_events.append_ledger(connection, kind, dict(row))
                connection.commit()
                brain_writer.refresh_digest(connection)
            finally:
                connection.close()
            return None
        return self.base.append(path, row)

    def read(self, path):
        name = str(path).replace('\\', '/')
        if name == '%s/memory-versions.jsonl' % self.role:
            return self._read_versions()
        if name == '%s/memory-sidecar.jsonl' % self.role:
            return self._read_sidecar()
        if name == '%s/delete-requests.jsonl' % self.role:
            connection = self._connect()
            try:
                rows = []
                for item in connection.execute('SELECT raw_json FROM delete_requests ORDER BY created_at'):
                    try:
                        rows.append(json.loads(item[0]))
                    except ValueError:
                        continue
                return rows
            finally:
                connection.close()
        if name == '%s/events.jsonl' % self.role:
            connection = self._connect()
            try:
                return brain_events.read_rows(connection, 'events')
            finally:
                connection.close()
        if name == '%s/event-stages.jsonl' % self.role:
            connection = self._connect()
            try:
                return brain_events.read_rows(connection, 'event-stages')
            finally:
                connection.close()
        kind = brain_events.ledger_kind(name, self.role)
        if kind is not None:
            connection = self._connect()
            try:
                return brain_events.read_ledger(connection, kind)
            finally:
                connection.close()
        return self.base.read(path)

    def replace(self, path, value):
        name = str(path).replace('\\', '/')
        if name == '%s/%s' % (self.role, brain_events.EVENT_STATE_FILE):
            from veil.brain.storage.brain_lock import write_lock
            with write_lock(self.base, self.role):
                if self.freeze_path.exists():
                    raise RuntimeError('memory writes are frozen for cutover')
                connection = self._connect()
                try:
                    brain_events.write_state(connection, 'event-dream', dict(value or {}))
                    brain_writer.refresh_digest(connection)
                finally:
                    connection.close()
            return None
        return self.base.replace(path, value)

    def read_state(self, path):
        name = str(path).replace('\\', '/')
        if name == '%s/%s' % (self.role, brain_events.EVENT_STATE_FILE):
            # Read-only: a busy writer must not make a missing lease look like an empty state.
            connection = self._read_connect()
            try:
                try:
                    row = connection.execute(
                        'SELECT payload_json FROM event_state WHERE key=?',
                        ('event-dream',)).fetchone()
                except sqlite3.OperationalError as exc:
                    if 'no such table' in str(exc).casefold():
                        return None  # pre-P3-2 DB has no event state yet
                    raise
                if row is None:
                    return None
                value = json.loads(row[0])
                return value if isinstance(value, dict) else None
            finally:
                connection.close()
        return None

    def read_tail(self, path, limit):
        name = str(path).replace('\\', '/')
        if name == '%s/memory-versions.jsonl' % self.role:
            return self._read_versions()[-limit:]
        kind = brain_events.ledger_kind(name, self.role)
        if kind is not None:
            connection = self._connect()
            try:
                return brain_events.read_ledger(connection, kind, limit=limit)
            finally:
                connection.close()
        return self.base.read_tail(path, limit)

    def _append_version(self, row):
        connection = self._connect()
        try:
            old = row.get('old_content')
            connection.execute(
                'INSERT INTO versions(memory_id,time,operation_reason,why_remembered,fields_json,'
                'old_content,old_sha256) VALUES(?,?,?,?,?,?,?)',
                (row.get('memory_id'), brain_writer.now(), row.get('operation_reason') or '',
                 row.get('why_remembered') or '', json.dumps(row.get('fields') or []),
                 old, brain_writer._sha(old) if isinstance(old, str) else None))
            connection.commit()
            brain_writer.refresh_digest(connection)
        finally:
            connection.close()

    def _read_versions(self):
        connection = self._read_connect()
        try:
            return [{'memory_id': row[0], 'time': row[1], 'operation_reason': row[2],
                     'why_remembered': row[3], 'fields': json.loads(row[4] or '[]'),
                     'old_content': row[5], 'old_sha256': row[6]}
                    for row in connection.execute(
                        'SELECT memory_id,time,operation_reason,why_remembered,fields_json,'
                        'old_content,old_sha256 FROM versions ORDER BY seq')]
        finally:
            connection.close()

    def _append_sidecar(self, row):
        raw = dict(row)
        connection = self._connect()
        try:
            kind = row.get('kind')
            memory_id = row.get('memory_id')
            when = row.get('time') or brain_writer.now()
            target = row.get('to')
            if not isinstance(target, str):
                # Historical merge rows named the target 'merged_into' instead of 'to'.
                target = row.get('merged_into') if isinstance(row.get('merged_into'), str) else None
            if kind not in ('link',):
                connection.execute('INSERT INTO sidecar_events(memory_id,kind,time,to_id,via,raw_json) '
                                   'VALUES(?,?,?,?,?,?)',
                                   (memory_id, kind, when, target, row.get('via'),
                                    json.dumps(raw, ensure_ascii=False, sort_keys=True)))
            # Keep sidecar_state in step with every folded field, so the Brain read paths
            # (brain_read/p4/health) see the same answer as Sidecar.all().
            if kind in ('lock', 'locked', 'unlock', 'unlocked'):
                locked = 1 if kind in ('lock', 'locked') else 0
                connection.execute(
                    "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json) VALUES(?,?, '[]','[]') "
                    'ON CONFLICT(memory_id) DO UPDATE SET locked=excluded.locked', (memory_id, locked))
            elif kind == 'link' and isinstance(row.get('to'), str):
                brain_writer.link(connection, memory_id, row['to'])
            elif kind == 'lan_edit':
                connection.execute(
                    "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json,lan_edited,"
                    "peter_after_lan) VALUES(?,0,'[]','[]',?,NULL) ON CONFLICT(memory_id) DO UPDATE SET "
                    'lan_edited=excluded.lan_edited, peter_after_lan=NULL', (memory_id, when))
            elif kind in ('peter_after_lan', 'seen'):
                value = when if kind == 'peter_after_lan' else None
                connection.execute(
                    "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json,peter_after_lan) "
                    "VALUES(?,0,'[]','[]',?) ON CONFLICT(memory_id) DO UPDATE SET "
                    'peter_after_lan=excluded.peter_after_lan', (memory_id, value))
            elif kind == 'source' and isinstance(row.get('via'), str):
                brain_writer.add_source(connection, memory_id, row['via'], when)
            elif kind in ('merged', 'merged_into') and target:
                connection.execute(
                    "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json,merged_into) "
                    "VALUES(?,0,'[]','[]',?) ON CONFLICT(memory_id) DO UPDATE SET merged_into=excluded.merged_into",
                    (memory_id, target))
            elif kind == 'unarchived':
                connection.execute('UPDATE sidecar_state SET merged_into=NULL WHERE memory_id=?',
                                   (memory_id,))
            connection.commit()
            brain_writer.refresh_digest(connection)
        finally:
            connection.close()

    def _read_sidecar(self):
        connection = self._read_connect()
        try:
            rows = []
            for raw in connection.execute('SELECT raw_json,time FROM sidecar_events ORDER BY seq'):
                try:
                    item = json.loads(raw[0]) if raw[0] else {}
                except ValueError:
                    continue
                if isinstance(item, dict):
                    item['time'] = item.get('time') or raw[1]
                    rows.append(item)
            return rows
        finally:
            connection.close()
