"""VEIL Brain SQLite schema, canonical digest, integrity check, and inspect CLI.

Commands:

    python -m veil.brain.storage.veil_brain check --db FILE
    python -m veil.brain.storage.veil_brain inspect --db FILE [--id ID] [--limit N]

The root veil_brain.py compatibility entrypoint forwards to this module for saved commands.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

SCHEMA_VERSION = 1


def _unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            return json.loads(value)
        except ValueError:
            return value[1:-1]
    return value


def parse_frontmatter(raw):
    """Read YAML frontmatter stored in Brain's raw Markdown / version history."""
    lines = raw.splitlines(keepends=True)
    if not lines or lines[0].strip() != '---':
        return {}, raw
    end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == '---'), None)
    if end is None:
        return {}, raw
    meta, key = {}, None
    for line in lines[1:end]:
        if not line.strip():
            continue
        if not line[:1].isspace() and not line.startswith('- '):
            key, _, value = line.partition(':')
            key = key.strip()
            meta[key] = value.strip() or []
        elif key is None:
            continue
        elif line.lstrip().startswith('- ') and isinstance(meta[key], list):
            meta[key].append(_unquote(line.lstrip()[2:]))
        elif isinstance(meta[key], str):
            # A long scalar wrapped onto indented continuation lines.
            meta[key] += ' ' + line.strip()
    for name, value in meta.items():
        if (name not in ('title', 'name', 'why_remembered') and isinstance(value, str)
                and value.startswith('[') and value.endswith(']')):
            meta[name] = [_unquote(item) for item in value[1:-1].split(',') if item.strip()]
        elif isinstance(value, str):
            meta[name] = _unquote(value)
    return meta, ''.join(lines[end + 1:])


SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE memories(
    id TEXT PRIMARY KEY, bucket TEXT NOT NULL, file_rel TEXT NOT NULL,
    title TEXT, name TEXT, body TEXT NOT NULL, body_sha256 TEXT NOT NULL,
    raw_markdown TEXT NOT NULL, raw_sha256 TEXT NOT NULL,
    frontmatter_raw TEXT NOT NULL, frontmatter_json TEXT NOT NULL,
    created TEXT, last_active TEXT, type TEXT, importance INTEGER, valence REAL, arousal REAL,
    domain_json TEXT, tags_json TEXT,
    why_remembered TEXT, meaning TEXT, source_tool TEXT, triggered_by TEXT,
    is_hidden INTEGER NOT NULL DEFAULT 0, is_tombstone INTEGER NOT NULL DEFAULT 0,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    erasure_mode TEXT, deleted_at TEXT, pinned INTEGER, protected INTEGER, anchor INTEGER,
    dont_surface INTEGER, digested INTEGER, resolved INTEGER, first_of_kind INTEGER,
    extra_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE versions(
    seq INTEGER PRIMARY KEY, memory_id TEXT NOT NULL, time TEXT, operation_reason TEXT,
    why_remembered TEXT, fields_json TEXT, old_content TEXT, old_sha256 TEXT, source_index INTEGER);
CREATE INDEX versions_memory_time ON versions(memory_id,time);
CREATE TABLE sidecar_events(
    seq INTEGER PRIMARY KEY, memory_id TEXT, kind TEXT, time TEXT, to_id TEXT, via TEXT,
    raw_json TEXT);
CREATE INDEX sidecar_memory ON sidecar_events(memory_id);
CREATE TABLE sidecar_state(
    memory_id TEXT PRIMARY KEY, locked INTEGER NOT NULL DEFAULT 0, lan_edited TEXT,
    peter_after_lan TEXT, links_json TEXT NOT NULL, sources_json TEXT NOT NULL, merged_into TEXT);
CREATE TABLE relations(
    memory_id TEXT NOT NULL, ord INTEGER NOT NULL, target_id TEXT, type TEXT, score REAL,
    status TEXT, auto INTEGER, label TEXT, PRIMARY KEY(memory_id, ord));
CREATE TABLE sources(
    memory_id TEXT NOT NULL, ord INTEGER NOT NULL, kind TEXT, ref TEXT, status TEXT,
    ranges_json TEXT, PRIMARY KEY(memory_id, ord));
CREATE TABLE quotes(
    memory_id TEXT NOT NULL, ord INTEGER NOT NULL, speaker TEXT, text TEXT,
    PRIMARY KEY(memory_id, ord));
CREATE TABLE vectors(
    memory_id TEXT PRIMARY KEY, dim INTEGER NOT NULL, vector BLOB NOT NULL,
    vector_sha256 TEXT NOT NULL, updated_at TEXT, content_hash TEXT, meaning_dim INTEGER,
    meaning_vector BLOB, meaning_sha256 TEXT);
CREATE TABLE events(event_id TEXT PRIMARY KEY, memory_id TEXT, source_count INTEGER NOT NULL DEFAULT 0);
CREATE TABLE event_sources(event_id TEXT NOT NULL, ord INTEGER NOT NULL, memory_id TEXT, part TEXT,
    PRIMARY KEY(event_id, ord));
CREATE TABLE event_stages(stage_id TEXT PRIMARY KEY, event_id TEXT, at TEXT, state TEXT);
"""


DIGEST_TABLES = ('memories', 'versions', 'sidecar_events', 'sidecar_state', 'relations',
                 'sources', 'quotes', 'vectors', 'events', 'event_sources', 'event_stages',
                 'event_ledger', 'event_ledger_imports', 'event_state', 'tombstones',
                 'delete_requests', 'experience_recoveries')


def _digest_table(connection, table, columns, update):
    # Preserve the historical JSON bytes, field order and complete row coverage.
    encode = json.JSONEncoder(ensure_ascii=False, default=_json_default, separators=(',', ':')).encode
    update(encode([table, columns]).encode('utf-8')[:-1] + b',[')
    rows = connection.execute('SELECT * FROM %s ORDER BY %s' % (table, ', '.join(columns)))
    separator = b''
    for row in rows:
        update(separator + encode(tuple(row)).encode('utf-8'))
        separator = b','
    update(b']]')


def _digest_columns(connection, table):
    return [row[1] for row in connection.execute('PRAGMA table_info(%s)' % table)]


def canonical_digest(connection):
    """Legacy single fingerprint, checked before migrating its trusted baseline."""
    digest = hashlib.sha256(b'[')
    separator = b''
    for table in DIGEST_TABLES:
        if columns := _digest_columns(connection, table):
            digest.update(separator)
            _digest_table(connection, table, columns, digest.update)
            separator = b','
    digest.update(b']')
    return digest.hexdigest()


def table_fingerprints(connection, tables=DIGEST_TABLES, *, legacy=None):
    fingerprints = {}
    separator = b''
    for table in tables:
        digest = hashlib.sha256()
        if columns := _digest_columns(connection, table):
            if legacy is None:
                _digest_table(connection, table, columns, digest.update)
            else:
                legacy.update(separator)

                def update(chunk):
                    legacy.update(chunk)
                    digest.update(chunk)

                _digest_table(connection, table, columns, update)
                separator = b','
        else:
            digest.update(b'null')
        fingerprints[table] = digest.hexdigest()
    return fingerprints


def _json_default(value):
    if isinstance(value, bytes):
        return {'hex': value.hex()}
    return str(value)


def digest_matches(connection, recorded):
    if not recorded:
        return False
    actual = (json.dumps(table_fingerprints(connection), sort_keys=True)
              if recorded.startswith('{') else canonical_digest(connection))
    return actual == recorded


def check_db(db_path):
    """Open a Brain db anywhere and re-verify internal integrity and the stored digest."""
    db_path = Path(db_path)
    from veil.brain.storage.brain_read import connect_readonly

    connection = connect_readonly(db_path)
    try:
        connection.execute('BEGIN')  # All reported facts come from one database snapshot.
        integrity = connection.execute('PRAGMA integrity_check').fetchone()[0]
        schema = connection.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
        digest = connection.execute("SELECT value FROM meta WHERE key='digest'").fetchone()
        counts = {table: connection.execute('SELECT COUNT(*) FROM %s' % table).fetchone()[0]
                  for table in ('memories', 'versions', 'sidecar_events', 'sidecar_state',
                                'vectors', 'events', 'event_sources')}
        dims = dict(connection.execute('SELECT dim, COUNT(*) FROM vectors GROUP BY dim'))
        recorded = digest[0] if digest else None
        digest_ok = digest_matches(connection, recorded)
    finally:
        connection.close()
    return {'integrity': integrity, 'schema': schema[0] if schema else None,
            'digest': recorded, 'digest_ok': digest_ok, 'counts': counts, 'dims': dims}


def inspect(db_path, memory_id=None, limit=10):
    from veil.brain.storage.brain_read import connect_readonly

    connection = connect_readonly(db_path)
    connection.row_factory = sqlite3.Row
    try:
        if memory_id:
            row = connection.execute('SELECT * FROM memories WHERE id=?', (memory_id,)).fetchone()
            if row is None:
                return '没有 ' + memory_id
            lines = ['# ' + str(row['title'] or row['name'] or row['id']),
                     '- id: %s  bucket: %s  type: %s' % (row['id'], row['bucket'], row['type']),
                     '- created: %s  importance: %s' % (row['created'], row['importance']),
                     '- flags: tombstone=%s deleted=%s hidden=%s pinned=%s protected=%s' % (
                         row['is_tombstone'], row['is_deleted'], row['is_hidden'],
                         row['pinned'], row['protected']),
                     '- body sha256: ' + str(row['body_sha256']), '']
            versions = connection.execute(
                'SELECT seq, time, operation_reason, old_sha256 FROM versions WHERE memory_id=? '
                'ORDER BY source_index', (memory_id,)).fetchall()
            lines.append('## 版本 (%d)' % len(versions))
            for item in versions:
                lines.append('- %s · %s · %s' % (item['time'], item['operation_reason'],
                                                 str(item['old_sha256'])[:12]))
            from veil.brain.storage.brain_read import continuation_targets
            links = continuation_targets(connection)
            state = connection.execute(f'SELECT s.*, {links} AS continuations FROM sidecar_state s WHERE memory_id=?',
                                       (memory_id,)).fetchone()
            if state:
                lines += ['', '## Sidecar',
                          '- locked: %s  merged_into: %s' % (state['locked'], state['merged_into']),
                          '- links: ' + state['continuations'],
                          '- sources: ' + state['sources_json']]
            vector = connection.execute('SELECT dim, vector_sha256 FROM vectors WHERE memory_id=?',
                                        (memory_id,)).fetchone()
            lines += ['', '## 向量：%s 维 %s' % (
                vector['dim'] if vector else '无',
                str(vector['vector_sha256'])[:12] if vector else '')]
            return '\n'.join(lines)
        rows = connection.execute(
            'SELECT id, title, created, importance, is_tombstone FROM memories '
            'ORDER BY created DESC, id LIMIT ?', (limit,)).fetchall()
        return '\n'.join('%s · %s · %s%s' % (row['id'], row['created'] or '',
                                              row['title'] or '',
                                              ' · 墓碑' if row['is_tombstone'] else '')
                         for row in rows)
    finally:
        connection.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description='VEIL Brain check and inspect.')
    sub = parser.add_subparsers(dest='command', required=True)
    chk = sub.add_parser('check', help='open a brain.db anywhere and verify it')
    chk.add_argument('--db', required=True)
    ins = sub.add_parser('inspect', help='read memories from a brain.db')
    ins.add_argument('--db', required=True)
    ins.add_argument('--id')
    ins.add_argument('--limit', type=int, default=10)
    args = parser.parse_args(argv)
    if args.command == 'check':
        result = check_db(args.db)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['integrity'] == 'ok' and result['digest_ok'] else 1
    print(inspect(args.db, args.id, args.limit))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
