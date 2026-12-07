"""P2-C: reversible tag restoration from the migration table."""
from __future__ import annotations

import argparse
import json
import sqlite3


def ensure_schema(connection):
    columns = {row[1] for row in connection.execute('PRAGMA table_info(memories)')}
    if 'category' not in columns:
        connection.execute("ALTER TABLE memories ADD COLUMN category TEXT NOT NULL DEFAULT 'unclassified'")
    connection.execute(
        'CREATE TABLE IF NOT EXISTS tag_migration(seq INTEGER PRIMARY KEY, memory_id TEXT,'
        'old_tags_json TEXT, old_domain_json TEXT, category TEXT, time TEXT)')
    connection.commit()


def restore_tags(connection):
    ensure_schema(connection)
    rows = connection.execute('SELECT memory_id,old_tags_json FROM tag_migration').fetchall()
    for memory_id, tags in rows:
        connection.execute('UPDATE memories SET tags_json=? WHERE id=?', (tags, memory_id))
    connection.commit()
    return {'restored': len(rows)}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('restore',))
    parser.add_argument('--db', required=True)
    args = parser.parse_args(argv)
    connection = sqlite3.connect(args.db)
    try:
        print(json.dumps(restore_tags(connection), ensure_ascii=False))
    finally:
        connection.close()


if __name__ == '__main__':
    main()
