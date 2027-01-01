"""VEIL Brain SQLite integrity check and inspect CLI.

Commands:

    python -m veil.brain.storage.veil_brain check --db FILE
    python -m veil.brain.storage.veil_brain inspect --db FILE [--id ID] [--limit N]

The root veil_brain.py compatibility entrypoint forwards to this module for saved commands.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from veil.brain.storage import brain_read
from veil.brain.storage.primitives import (
    DIGEST_TABLES,
    SCHEMA,
    SCHEMA_VERSION,
    _digest_table,
    canonical_digest,
    digest_matches,
    parse_frontmatter,
    table_fingerprints,
)

__all__ = (
    'DIGEST_TABLES', 'SCHEMA', 'SCHEMA_VERSION', '_digest_table',
    'canonical_digest', 'check_db', 'digest_matches', 'inspect', 'main',
    'parse_frontmatter', 'table_fingerprints',
)


def check_db(db_path):
    """Open a Brain db anywhere and re-verify internal integrity and the stored digest."""
    db_path = Path(db_path)
    connection = brain_read.connect_readonly(db_path)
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
    connection = brain_read.connect_readonly(db_path)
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
            links = brain_read.continuation_targets()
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
