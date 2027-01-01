"""Initialize and upgrade the current SQLite stores."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from veil.brain.storage import brain_events
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.primitives import SCHEMA


UPGRADE_REQUIRED = '旧记忆格式尚未完成升级。请保留完整数据备份，先用 55d371f5 完成迁移及旧故事归一，再启动当前版本。'
MIGRATIONS = ('raw_card_prefix_v1', 'continuations_v1', 'event_history_v1',
              'event_native_fields_v1', 'p7_sidecar_state_v1')


def require_current(db, role_dir):
    if any((role_dir / name).is_file() for name in brain_events.RETIRED_EVENT_FILES):
        raise ValueError('检测到旧事件账本，未导入或删除。' + UPGRADE_REQUIRED)
    columns = ("SELECT t.name,c.name FROM sqlite_schema t JOIN pragma_table_info(t.name) c "
               "WHERE t.type='table' AND t.name NOT LIKE 'sqlite_%'")
    with closing(sqlite3.connect(':memory:')) as reference:
        reference.executescript(SCHEMA)
        if not set(reference.execute(columns)) <= set(db.execute(columns)):
            raise ValueError(UPGRADE_REQUIRED)
    files = ('memory/_agent/state.jsonl', 'memory/_agent/write-reconciliation.jsonl')
    if (any((role_dir / name).is_file() for name in files)
            or ((role_dir / 'memory/_agent/write-reconciliation.key').is_file()
                and not db.execute("SELECT 1 FROM meta WHERE key='write_fingerprint_key'").fetchone())
            or not set(MIGRATIONS) <= {r[0] for r in db.execute("SELECT key FROM meta WHERE value='1'")}
            or db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() != (str(brain_events.SCHEMA_VERSION),)
            or not db.execute("SELECT 1 FROM meta WHERE key='digest' AND substr(value,1,1)='{' ").fetchone()
            or db.execute("SELECT 1 FROM memories WHERE typeof(raw_markdown)!='blob' LIMIT 1").fetchone()
            or db.execute("SELECT 1 FROM sidecar_state WHERE links_json!='[]' LIMIT 1").fetchone()
            or db.execute("SELECT 1 FROM events WHERE json_extract(payload_json,'$.story_pending') LIMIT 1").fetchone()):
        raise ValueError(UPGRADE_REQUIRED)

    if brain_events.has_legacy_event_state(db):
        raise ValueError('Legacy unfinished or duplicate events require recovery with VEIL 865e063b on an isolated copy before startup.')


@contextmanager
def profile_revisions(path, profile_version, *, writing=False, legacy_paths=()):
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if writing or version == 0:
            db.execute('BEGIN IMMEDIATE')
            version = db.execute('PRAGMA user_version').fetchone()[0]
        if version == 0:
            if any(p.exists() for p in legacy_paths):
                raise ValueError(f'{path.name} 尚未初始化且存在早期档案，已保留原件，未创建空档案。')
            db.execute('CREATE TABLE revisions (seq INTEGER PRIMARY KEY, body TEXT, change TEXT)')
            empty = {
                'version': profile_version, 'updated_at': '',
                'facts': {'text': '', 'updated_at': '', 'lan_text': []},
                'growth': {'text': '', 'updated_at': ''},
                'relationship': {'items': [], 'vetoed': [], 'updated_at': ''},
                'ongoing': {'items': [], 'updated_at': ''},
            }
            db.execute('INSERT INTO revisions(body) VALUES(?)', (json.dumps(empty),))
            db.execute('PRAGMA user_version=1')
        elif version != 1:
            raise ValueError(f'{path.name} 的数据库版本不受支持。')
        yield db

def index_library_text(db):
    # Contentless trigram indexes are rebuilt from the current authority once, and maintained by SQLite.
    previous = db.execute("SELECT sql FROM sqlite_schema WHERE name='library_event_stages_insert'").fetchone()
    if previous and 'char(1)' in previous[0]:
        return
    fields = (
        ('memories', ('title','name','id','why_remembered','body'),
         "coalesce(nullif({p}title,''),nullif({p}name,''),{p}id)||' '||coalesce({p}why_remembered,'')"
         "||' '||coalesce({p}body,'')||' '||{p}id"),
        ('events', ('story',), '{p}story'),
        # Mask escaped backslashes with a control byte that cannot occur literally in JSON.
        # Then replace true NUL escapes before the older JSON decoder gets the value.
        ('event_stages', ('payload_json',), "CASE WHEN json_valid({p}payload_json) THEN json_extract("
         "replace(replace(replace({p}payload_json -> '$.why',char(92)||char(92),char(1)),"
         "char(92)||'u0000',' '),char(1),char(92)||char(92)),'$') END"),
    )
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='library_memories'").fetchone():
        db.execute('PRAGMA secure_delete=ON')
        for table, _, _ in fields:
            index = 'library_' + table
            for change in ('insert', 'delete', 'update'):
                db.execute(f'DROP TRIGGER IF EXISTS {index}_{change}')
            db.execute(f'DROP TABLE IF EXISTS {index}')
    for table, columns, text in fields:
        index = 'library_' + table
        # Older trigram tokenizers stop at NUL. JSON quoting keeps the same ASCII/CJK
        # anchor characters intact; the final match still checks the unmodified text.
        text = f"nullif(json_quote({text}),'null')"
        try:
            db.execute(f"CREATE VIRTUAL TABLE {index} USING fts5(text,content='',tokenize='trigram',detail=none,columnsize=0)")
        except sqlite3.OperationalError as exc:
            if table == 'memories' and str(exc) in ('no such module: fts5','no such tokenizer: trigram'):
                return
            raise
        db.execute(f'INSERT INTO {index}(rowid,text) SELECT rowid,{text.format(p="")} FROM {table}')
        insert = f'INSERT INTO {index}(rowid,text) VALUES(new.rowid,{text.format(p="new.")});'
        remove = f"INSERT INTO {index}({index},rowid,text) VALUES('delete',old.rowid,{text.format(p='old.')});"
        changed = ' OR '.join(f'new.{column} IS NOT old.{column}' for column in columns)
        for change, sql, when in (('insert',insert,''), ('delete',remove,''),
                                  ('update of ' + ','.join(columns),remove+insert,' WHEN '+changed)):
            db.execute(f'CREATE TRIGGER {index}_{change.split()[0]} AFTER {change} ON {table}{when} BEGIN {sql} END')


def migrate_role(store, role):
    """Open a current role; create indexes for a fresh database."""
    role_dir = Path(store.root) / role
    path = role_dir / 'brain.db'
    if not path.is_file():
        raise FileNotFoundError(path)
    with write_lock(store, role), closing(sqlite3.connect(path, timeout=30)) as db:
        require_current(db, role_dir)
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("CREATE INDEX IF NOT EXISTS versions_memory_time ON versions(memory_id,time)")
            db.execute("CREATE INDEX IF NOT EXISTS pending_deletes ON delete_requests(memory_id) WHERE status='pending'")
            db.execute("CREATE INDEX IF NOT EXISTS events_memory ON events(memory_id)")
            db.execute("CREATE INDEX IF NOT EXISTS stages_owner ON event_stages(event_id)")
            db.execute("CREATE INDEX IF NOT EXISTS relations_continued_by ON relations(target_id,memory_id) WHERE type='continuation'")
            index_library_text(db)
