"""Tests for P4 Brain APIs, P5 strictly read-only health engine, and expanded diagnostics."""
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen

from veil.brain import brain_health, brain_p4_api
from veil.brain.recall import recall_reports
from veil.brain.storage import brain_read
from veil.server import web_agent
from veil.system import request_snapshots


def create_report_fixture_schema(conn):
    conn.executescript("""
    CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE memories(
        id TEXT PRIMARY KEY, title TEXT, name TEXT, created TEXT, last_active TEXT,
        type TEXT, bucket TEXT, importance REAL, pinned INTEGER,
        why_remembered TEXT, body TEXT, body_sha256 TEXT, raw_markdown TEXT,
        vector_state TEXT DEFAULT 'ready', is_tombstone INTEGER DEFAULT 0, is_deleted INTEGER DEFAULT 0
    );
    CREATE TABLE relations(memory_id TEXT, ord INTEGER, target_id TEXT, type TEXT);
    CREATE TABLE sidecar_state(
        memory_id TEXT PRIMARY KEY, locked INTEGER, links_json TEXT,
        sources_json TEXT, merged_into TEXT, lan_edited TEXT, peter_after_lan TEXT
    );
    CREATE TABLE versions(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, memory_id TEXT, time TEXT,
        operation_reason TEXT, why_remembered TEXT, fields_json TEXT,
        old_content TEXT, old_sha256 TEXT
    );
    CREATE TABLE vectors(memory_id TEXT PRIMARY KEY, dim INTEGER, content_hash TEXT, vector BLOB);
    CREATE TABLE tombstones(memory_id TEXT PRIMARY KEY, deleted_at TEXT, reason_hash TEXT);
    CREATE TABLE delete_requests(request_id TEXT PRIMARY KEY, memory_id TEXT, reason TEXT, status TEXT, created_at TEXT, raw_json TEXT);
    CREATE TABLE write_journal(seq INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT, operation TEXT, memory_id TEXT, detail_json TEXT, status TEXT);
    CREATE TABLE events(event_id TEXT PRIMARY KEY, story TEXT, title TEXT, status TEXT, first_at TEXT, last_at TEXT, created_at TEXT, updated_at TEXT, story_source TEXT, memory_id TEXT, payload_json TEXT);
    CREATE TABLE event_stages(stage_id TEXT PRIMARY KEY, event_id TEXT, at TEXT, state TEXT, text TEXT, facts_json TEXT, ord INTEGER, payload_json TEXT);
    CREATE TABLE event_ledger(id INTEGER PRIMARY KEY AUTOINCREMENT, ledger_seq INTEGER, kind TEXT, source_file TEXT, source_seq INTEGER, at TEXT, event_id TEXT, stage_id TEXT, memory_id TEXT, payload_json TEXT);
    """)


def _build_fixture_db(db_path: Path):
    conn = sqlite3.connect(db_path)
    create_report_fixture_schema(conn)
    b1 = '雨天一起去旧书店看手绘地图，在二楼窗边待了一下午。'
    s1 = hashlib.sha256(b1.encode('utf-8')).hexdigest()
    conn.execute(
        "INSERT INTO memories(id, title, created, type, bucket, importance, pinned, why_remembered, body, body_sha256, raw_markdown, vector_state) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ('m1', '雨天旧书店', '2026-11-25T14:00:00+08:00', 'memory', 'dynamic', 8, 1, '共同避雨的下午', b1, s1, b'---\nid: m1\n---\n', 'pending'),
    )
    conn.execute(
        "INSERT INTO sidecar_state VALUES('m1', 1, '[]', '[{\"kind\":\"chat\",\"time\":\"2026-11-25T14:05:00\"}]', NULL, NULL, NULL)"
    )
    conn.execute("INSERT INTO relations VALUES('m1',0,'missing_id','continuation')")
    conn.execute(
        "INSERT INTO versions(memory_id, time, operation_reason, old_content, old_sha256) VALUES('m1', '2026-11-25T15:00:00+08:00', 'Lan 编辑', '旧版内容', 'abc')"
    )
    conn.execute(
        "INSERT INTO events(event_id,title,status,first_at,last_at,story_source,memory_id,payload_json) VALUES('ev1', '旧书店避雨', 'active', '2026-11-25', '2026-11-25', 'model', 'm1', '{\"story_pending\": true}')"
    )
    conn.execute(
        "INSERT INTO write_journal(time, operation, memory_id, detail_json, status) VALUES('2026-11-25T14:00:00+08:00', 'hold', 'm1', '{\"title\":\"雨天旧书店\"}', 'saved_index_pending')"
    )
    conn.commit()
    conn.close()


class P4P5BrainRoutesTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data_root = Path(tmp.name) / 'data'
        self.role_dir = self.data_root / 'peter'
        self.role_dir.mkdir(parents=True)
        self.db_path = self.role_dir / 'brain.db'
        _build_fixture_db(self.db_path)
        self.before_db_bytes = self.db_path.read_bytes()

        (self.role_dir / 'recall-diagnostics.jsonl').write_text(json.dumps({
            'request_id': 'req_1',
            'time': '2026-11-25T16:00:00+08:00',
            'ombre': ['m1'],
            'judge': {'status': 'chosen', 'candidates': 1, 'picked': ['m1']},
            'relationship_base': {'items': ['r1'], 'chars': 10},
            'budget': {'space': 8000, 'memory_used': 200},
        }) + '\n', encoding='utf-8')

        store = SimpleNamespace(root=self.data_root, read_tail=lambda *_a: [])
        cfg = SimpleNamespace(id='peter')
        auth = SimpleNamespace(db_path=self.db_path)
        memory = SimpleNamespace(brain_authority=auth)
        chat = SimpleNamespace(cfg=cfg, store=store, memory=memory, experience=SimpleNamespace(status=lambda **kw: {'enabled': True, 'available': True, 'pending_chars': 120, 'min_chars': 3000, 'spent_today': '0.01'}), profile=SimpleNamespace(status=lambda: {'available': True}, section_budget_status=lambda: {'used_bytes': 200, 'max_bytes': 3000}))
        self.hub = SimpleNamespace(name='Peter', ready=True, stopped=False, data_root=self.data_root, chat=chat, memory_tools=None)
        self.req = web_agent.LocalRequestHandler.__new__(web_agent.LocalRequestHandler)
        self.req.server = SimpleNamespace(hub=self.hub, token='tok-test', gateway_token=None, server_address=('127.0.0.1', 65100))
        self.req.headers = {'Host': '127.0.0.1:65100', 'X-Token': 'tok-test'}


    def get(self, path, status=200):
        from starlette.applications import Starlette
        from starlette.testclient import TestClient
        app = Starlette(routes=type(self.req).routes(self.req.server))
        with TestClient(app, base_url='http://127.0.0.1:65100') as client:
            response = client.get(path, headers={'X-Token': 'tok-test'})
        actual, payload = response.status_code, response.json()
        self.assertEqual(actual, status, payload)
        return payload

    def library(self, query, status=200):
        return self.get('/api/memory/library?' + query, status)

    @contextmanager
    def library_reads(self):
        connect = brain_read.connect_readonly
        queries = []
        def traced(path):
            db = connect(path)
            db.set_trace_callback(queries.append)
            return db
        with patch.object(brain_read, 'connect_readonly', side_effect=traced):
            yield queries

    def test_activity_does_not_describe_unconfirmed_legacy_receipt_as_saved(self):
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("INSERT INTO write_journal(time,operation,memory_id,detail_json,status) VALUES(?,?,?,?,?)",
                         ('2026-12-30T12:30:00+00:00','legacy_claim',None,'{}','unconfirmed'))
            conn.execute("INSERT INTO write_journal(time,operation,memory_id,detail_json,status) VALUES(?,?,?,?,?)",
                         ('2026-12-30T12:31:00+00:00','hold','m1','{"reason":"real experience"}','pending'))
            conn.commit()
        before = self.db_path.read_bytes()
        overview = self.get('/api/brain/overview')
        activity = next(row for row in overview['activities'] if '写入未确认' in row['title'])
        self.assertNotIn('已同步写入', activity['detail'])
        pending = next(row for row in overview['activities'] if '索引待更新' in row['title'])
        self.assertEqual(pending['detail'], 'real experience')
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_overview_skips_bodies_and_library_keeps_version_count_without_mutation(self):
        lib = self.library('q=%E6%97%A7%E4%B9%A6%E5%BA%97&status=locked')
        self.assertEqual(1, lib['filtered'])
        self.assertEqual('m1', lib['items'][0]['memory_id'])
        self.assertEqual(1, lib['items'][0]['version_count'])
        self.assertEqual(self.before_db_bytes, self.db_path.read_bytes())
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("INSERT INTO memories(id, bucket, pinned, vector_state) VALUES ('old', 'archive', 1, 'pending')")
            conn.execute("INSERT INTO memories(id, is_deleted, pinned, vector_state) VALUES ('gone', 1, 1, 'pending')")
            conn.execute("INSERT INTO tombstones(memory_id) VALUES ('removed')")
            conn.commit()
        before = self.db_path.read_bytes()
        with self.library_reads() as queries:
            overview = self.get('/api/brain/overview')
        self.assertFalse(any('old_content' in q for q in queries))
        self.assertTrue(any('雨天旧书店' in row['title'] for row in overview['activities']))
        self.assertTrue(all(set(row) == {'title', 'time', 'detail'} for row in overview['activities']))
        self.assertNotIn('trends', overview)
        self.assertNotIn('recall_config', overview)
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertEqual(4, len(overview['layers']))
        standalone = self.get('/api/brain/growth?range=7d')
        summary = standalone['summary']
        self.assertEqual({'days', 'summary'}, set(standalone))
        self.assertEqual(overview['counts'], dict(
            active=1, pinned=1, archived=1, tombstones=1, pending_vector=1,
            events_total=1, events_pending_story=1, events_pending_review=0,
            week_added=summary['actual_added'], week_updated=summary['actual_updated'],
            by_bucket={'dynamic': 1}, by_type={'memory': 1},
        ))
        self.assertEqual(standalone['days'], overview['growth']['days'])
        self.assertEqual({k: v for k, v in standalone['summary'].items() if k != 'last_updated_at'},
                         {k: v for k, v in overview['growth']['summary'].items() if k != 'last_updated_at'})

    def test_overview_rejects_missing_current_columns_without_writing(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute('ALTER TABLE memories DROP COLUMN vector_state')
            db.execute('ALTER TABLE events DROP COLUMN payload_json')
        before = self.db_path.read_bytes()
        self.assertIn('error', self.get('/api/brain/overview', status=503))
        self.assertEqual(before, self.db_path.read_bytes())

    def test_missing_store_profile_and_paused_services_are_not_reported_as_running(self):
        chat = self.hub.chat
        chat.memory.brain_authority.db_path = self.role_dir / 'missing.db'
        chat.profile = None
        chat.experience.status = lambda **kw: {'enabled': True, 'available': False}
        overview = self.get('/api/brain/overview')
        for layer in overview['layers']:
            self.assertFalse(layer['running'] or layer['ready'] or layer['tone'] == 'good', layer)

    def test_cognition_view_reads_profile_history_once_without_loading_persona(self):
        profile = self.hub.chat.profile
        profile.read_version_history = Mock(return_value=[{
            'action': 'save_facts', 'before': {'facts': {'text': 'Old fixture'}},
            'after': {'facts': {'text': 'New fixture'}},
        }])
        with patch('veil.persona.persona_versions.peter_page', side_effect=AssertionError('not a persona read')):
            view = self.get('/api/character-page?view=cognition')
        profile.read_version_history.assert_called_once_with()
        self.assertEqual(len(view['versions']), 1)
        self.assertIn('+New fixture', view['versions'][0]['diff'])
        self.assertFalse(view['consolidation']['available'])
        consolidation = self.hub.chat.consolidation = Mock()
        consolidation.history.return_value = {'available': True, 'recent_runs': []}
        self.assertTrue(self.get('/api/character-page?view=cognition')['consolidation']['available'])
        consolidation.history.assert_called_once_with(before='')
        consolidation.history.reset_mock()
        profile.read_version_history.reset_mock()
        self.assertTrue(self.get('/api/character-page?view=dream-history&before=cons-old')['available'])
        consolidation.history.assert_called_once_with(before='cons-old')
        profile.read_version_history.assert_not_called()
        consolidation.status.assert_not_called()
        profile.read_version_history.side_effect = OSError('fixture history unavailable')
        with self.assertLogs('veil.server.local_http', level='WARNING'):
            degraded = self.get('/api/character-page?view=cognition')
        self.assertEqual(view['learned'], degraded['learned'])
        self.assertEqual([], degraded['versions'])

    def test_health_uses_one_sqlite_snapshot_during_concurrent_memory_writes(self):
        with closing(sqlite3.connect(self.db_path)) as writer:
            writer.execute('PRAGMA journal_mode=WAL')
        read = brain_health._read_health_memory_rows
        def after_memories(conn, deadline):
            result = read(conn, deadline)
            with closing(sqlite3.connect(self.db_path)) as writer, writer:
                writer.execute("INSERT INTO events(event_id,title,status,memory_id,payload_json) "
                               "VALUES('concurrent','Later event','open','m1','{}')")
            return result
        with patch.object(brain_health, '_read_health_memory_rows', side_effect=after_memories):
            report = brain_health.run_health_scan(self.data_root, 'peter', self.db_path, persist=False)
        self.assertEqual(1, report['stats']['events_total'])
        with closing(sqlite3.connect(self.db_path)) as reader:
            self.assertEqual(2, reader.execute('SELECT count(*) FROM events').fetchone()[0])

    def test_health_in_delete_mode_does_not_block_a_concurrent_commit(self):
        read = brain_health._read_health_memory_rows

        def after_memories(conn, deadline):
            result = read(conn, deadline)
            with closing(sqlite3.connect(self.db_path, timeout=0)) as writer, writer:
                self.assertEqual('delete', writer.execute('PRAGMA journal_mode').fetchone()[0])
                writer.execute("UPDATE events SET title='Concurrent edit'")
            return result

        with patch.object(brain_health, '_read_health_memory_rows', side_effect=after_memories):
            report = brain_health.run_health_scan(self.data_root, 'peter', self.db_path, persist=False)
        self.assertFalse(report['incomplete'])

    def test_health_keeps_latest_failure_visible_after_an_unrelated_dismissal(self):
        report = brain_health.run_health_scan(
            self.data_root, 'peter', self.db_path,
            experience_status={'enabled': True, 'available': False, 'pending_chat': 3},
            persist=False,
        )
        self.assertEqual('warn', next(c['severity'] for c in report['checks'] if c['id'] == 'H-9'))

    def test_library_counts_confirmed_recall_not_planned_or_rolled_back(self):
        from veil.core.veil_agent import Store
        store = Store(self.data_root)
        self.hub.chat.store = store
        store.append('peter/context-log.jsonl', {'request_id': 'legacy', 'memory_ids': ['m1']})
        for request_id, delivered in [('finished', True), ('cancelled', False), ('not-sent', None)]:
            store.append('peter/context-log.jsonl',
                         {'request_id': request_id, 'recall_basis': 'preflight', 'memory_ids': ['m1']})
            if delivered is not None:
                store.append('peter/recall-diagnostics.jsonl', {'request_id': request_id,
                             'lifecycle': {'received': ['m1'], 'delivered': delivered}})
        item = self.get('/api/memory/library?id=m1')['items'][0]
        self.assertEqual(2, item['recalled'])  # one historical receipt plus one modern completion

    def test_library_exact_id_ignores_search_page_and_keeps_real_source(self):

        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE memories SET title=?, bucket='archive' WHERE id='m1'", ('原文来源',))
            conn.execute("UPDATE sidecar_state SET sources_json=? WHERE memory_id='m1'",
                         (json.dumps([{'time': '2026-11-25', 'via': 'experience-rewrite'}]),))
            conn.executemany(
                "INSERT INTO memories(id, title, created, type, bucket, body) "
                "VALUES(?, ?, '2026-11-26', 'memory', 'dynamic', 'contains m1')",
                [(f'decoy-{i}', '原文来源') for i in range(32)],
            )

        with patch.object(brain_read, 'memory_edit_revision', wraps=brain_read.memory_edit_revision) as revision:
            listed = self.library('q=m1&status=all&limit=1')
            self.assertEqual(33, listed['filtered'])
            self.assertNotEqual('m1', listed['items'][0]['memory_id'])
            self.assertEqual(1, revision.call_count)

        with self.library_reads() as queries:
            exact = self.library('id=m1&q=decoy&offset=30')
        body_queries = [sql for sql in queries if 'SELECT m.id' in sql and 'm.body,' in sql]
        self.assertEqual(1, len(body_queries))
        self.assertIn(json.dumps(["m1"]), body_queries[0])
        self.assertEqual('m1', exact['items'][0]['memory_id'])
        self.assertTrue(exact['items'][0]['archived'])
        self.assertEqual('experience', exact['items'][0]['source_channel'])
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE memories SET type='note' WHERE id='decoy-0'")
        with self.library_reads() as queries:
            ordinary = self.library('status=all&kind=all&limit=1')
        selected = ordinary['items'][0]
        relevant = [sql for sql in queries if 'SELECT m.id,' in sql and 'm.body,' in sql]
        self.assertEqual(1, len(relevant))
        self.assertIn(json.dumps([selected['memory_id']]), relevant[0])
        self.assertTrue(any('LIMIT 1 OFFSET 0' in sql for sql in queries))
        self.assertEqual('note', self.library('id=decoy-0')['items'][0]['kind'])
        self.assertEqual('原文来源', self.library('id=decoy-0')['items'][0]['title'])
        self.assertEqual(1, self.library('status=all&source=experience')['filtered'])
        self.library('id=missing', status=404)

    def test_library_search_reaches_visible_full_event_not_a_retired_story(self):
        from urllib.parse import urlencode

        from veil.brain.storage.brain_migrate import index_library_text

        def found(text, status='active'):
            return self.library(urlencode(dict(q=text,status=status)))['filtered']

        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE events SET story=? WHERE event_id='ev1'", ('长故事里的无词界检索点，文字I+🐦和Straße。',))
            conn.execute("INSERT INTO events(event_id,memory_id,status,story,payload_json) "
                         "VALUES ('obsolete','m1','merged','Retired detail.','{}')")
            conn.execute("INSERT INTO event_stages(stage_id,event_id,state,ord,payload_json) VALUES('st','ev1','committed',0,?)",
                         (json.dumps(dict(why='仍想留住画面')),))
            conn.execute("UPDATE memories SET why_remembered='' WHERE id='m1'")
        expected = {q: found(q) for q in ('词界检索','故事','I+🐦','STRASSE','Retired','留住画')}
        self.assertEqual(list(expected.values()), [1,1,1,1,0,1])
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            index_library_text(conn)
        self.assertEqual({q: found(q) for q in expected}, expected)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE events SET story='记忆改写后的颜色' WHERE event_id='ev1'")
            conn.execute("UPDATE memories SET bucket='archive' WHERE id='m1'")
        self.assertEqual(found('词界检索', 'all'), 0)
        self.assertEqual(found('记忆改写'), 0)
        self.assertEqual(found('记忆改写', 'archived'), 1)

    def test_state_transactions_match_growth_and_daily_details(self):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executemany(
                "INSERT INTO write_journal(time, operation, memory_id, detail_json, status) "
                "VALUES(?, 'state', 'm1', ?, ?)",
                [('2026-11-26T09:00:00+08:00', '{"archived":true,"deleted":null}', 'saved'),
                 ('2026-11-27T10:00:00+08:00', '{"archived":false}', 'saved'),
                 ('2026-11-28T10:30:00+08:00', '{"locked":true}', 'saved'),
                 ('2026-11-28T11:00:00+08:00', '{"deleted":true}', 'saved'),
                 ('2026-11-28T11:30:00+08:00', '{"archived":true}', 'rolled_back')],
            )
        for day, expected in [(26, 'archived'), (27, 'restored'), (28, 'deleted')]:
            date = f'2026-11-{day}'
            result = self.get('/api/brain/day-changes?date=' + date)
            self.assertEqual([expected], [item['kind'] for item in result['changes']])
        growth = self.get('/api/brain/growth?range=custom&from_date=2026-11-26&to_date=2026-11-28')
        self.assertEqual([1, 1, 1], [growth['summary']['actual_' + key]
                                     for key in ('archived', 'restored', 'deleted')])

    def test_health_archive_shared_history(self):
        from starlette.applications import Starlette
        from starlette.testclient import TestClient
        app = Starlette(routes=type(self.req).routes(self.req.server))
        url = '/api/brain/health/archive'
        key = '2027-01-01-000'
        with TestClient(app, base_url='http://127.0.0.1:65100', headers=self.req.headers) as client:
            def write(action, status=200, **fields):
                response = client.post(url, json=dict(action=action, key=key, **fields))
                self.assertEqual(response.status_code, status, response.text)
                return response.json()

            self.assertEqual(client.get(url).json()['issues'], [])
            original = '## 检查\n[[m1]] 私人内容'
            write('create', report=original)
            write('create', 409, report='覆盖')
            self.assertEqual(client.get(url).json()['issues'], [key])
            self.hub.chat.cfg.id = 'other'
            self.assertEqual(client.get(url).json()['issues'], [])
            write('read', 404)
            self.hub.chat.cfg.id = 'peter'
            old = write('read')['archive_id']
            write('notes', archive_id=old, revision=1, text='批注')
            write('notes', 409, archive_id=old, revision=1, text='另一端的批注')
            write('draft', 400, archive_id=old, revision=2, text='旧客户端')
            self.assertEqual(write('read'), dict(archive_id=old, report=original, notes='批注', revision=2))
            write('delete', archive_id=old, revision=2)

            rebuilt = write('create', report=original)
            current = rebuilt['archive_id']
            self.assertNotEqual(current, old)
            for action in ('notes', 'delete', 'artwork', 'resolve', 'append'):
                write(action, 409, archive_id=old, revision=1, text='旧页面')
                write(action, 409, revision=1, text='无编号页面')
                self.assertEqual(write('read'), rebuilt)
            write('notes', archive_id=current, revision=1, text='新批注')
            self.assertTrue(client.get(url).json()['covers'][key]['annotated'])
            image = 'data:image/svg+xml;base64,PHN2Zy8+'
            write('artwork', 400, archive_id=current, revision=2, artwork=['https://example.invalid/x'])
            write('artwork', archive_id=current, revision=2, artwork=[image])
            write('resolve', 409, archive_id=current, revision=2, index=0)
            write('resolve', archive_id=current, revision=3, index=0)
            self.assertEqual(write('read')['resolved'], [0])
            self.assertEqual(write('read')['artwork'], [image])
            self.assertEqual(write('resolve', archive_id=current, revision=4, index=0)['resolved'], [])
            append = dict(archive_id=current, text='随笔')
            write('notes', archive_id=current, revision=5, text='## 检查\n章节批注')
            write('append', revision=6, **append)
            self.assertEqual(write('append', revision=7, **append)['notes'].count('## 角色总评'), 1)
            write('delete', archive_id=current, revision=8)
            self.assertEqual(client.get(url).json()['issues'], [])
            key = '../other'
            write('create', 400, report='test')
            key = '2027-01-01-001'
            write('create', report=original)
            from veil.brain.brain_health import health_reports_dir
            path = health_reports_dir(self.hub.chat.store.root, 'peter') / 'archive' / (key + '.json')
            path.write_text('{broken', encoding='utf-8')
            self.assertIn('损坏', write('read', 500)['error'])
            self.assertEqual(path.read_text(encoding='utf-8'), '{broken')
        self.assertEqual(self.before_db_bytes, self.db_path.read_bytes())

    def test_health_scan_is_strictly_read_only_and_exports_sanitized_report(self):
        response = self.req._post_brain_health_scan({})
        status, payload = response.status_code, json.loads(response.body)
        self.assertEqual(200, status)
        self.assertTrue(payload['read_only'])
        report = payload['report']
        ids = {c['id']: c for c in report['checks']}
        self.assertEqual('warn', ids['H-3']['severity'])  # dangling link m1 -> missing_id
        self.assertEqual('warn', ids['H-5']['severity'])  # story_pending=True
        self.assertEqual('warn', ids['H-7']['severity'])  # vector_state='pending'
        self.assertEqual(self.before_db_bytes, self.db_path.read_bytes())

        exp = self.get('/api/brain/health/export?format=markdown')
        self.assertIn('VEIL Brain', exp['text'])
        self.assertNotIn('在二楼窗边待了一下午', exp['text'])

    def test_diagnostics_scan_and_export_use_the_real_http_routes(self):
        self.hub.chat.tool_inventory_snapshot = {'rows': [], 'over': [{'kind': 'always_on'}]}
        self.hub.chat.store.read_tail = Mock(return_value=[])
        log = self.role_dir / 'context-log.jsonl'
        stamp = datetime.now().astimezone().isoformat()
        log.write_text(json.dumps({'time': stamp, 'request_id': 'fixture-call', 'sent': True,
                                   'usage_status': 'reported', 'actual_input_tokens': 10, 'cached_tokens': 3}),
                       encoding='utf-8')
        history = self.role_dir / 'health-reports' / 'health-snapshots.jsonl'
        history.parent.mkdir()
        history.write_text('{"day":"2026-11-25","active_memories":1}\n'
                           '{"day":"2026-11-26","active_memories":3}', encoding='utf-8')
        server = web_agent.start_server(self.hub, 'tok-test', 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = f'http://127.0.0.1:{server.server_address[1]}'

        def http(path, body=None):
            headers = {'X-Token': 'tok-test', 'Content-Type': 'application/json'}
            data = json.dumps(body).encode() if body is not None else None
            with urlopen(Request(origin + path, data=data, headers=headers), timeout=5) as response:
                return json.load(response)

        calls, open_path = [], Path.open
        def track(path, *args, **kwargs):
            calls.append(path.name)
            return open_path(path, *args, **kwargs)

        with patch.object(Path, 'open', track):
            overview = http('/api/diagnostics/overview')
            self.assertTrue(any(row['id'] == 'budget-always-on' for row in overview['config']))
            self.assertEqual(calls.count('tools.jsonl'), 1)
            self.assertFalse((self.role_dir / 'diagnostics-snapshot.json').exists())
            calls.clear()
            self.assertIn('工具', http('/api/diagnostics/report')['text'])
            self.assertEqual(calls.count('tools.jsonl'), 1)
            self.hub.chat.store.read_tail.assert_not_called()

            calls.clear()
            self.assertIsNone(http('/api/brain/health')['report'])
            http('/api/brain/overview')
            self.assertNotIn(history.name, calls)
            report = http('/api/brain/health/scan', {'from': '2026-11-25', 'to': '2026-11-26'})['report']
            self.assertEqual(report['period']['historical_state']['delta']['active_memories'], 2)
            self.assertEqual(calls.count('context-log.jsonl'), 1)
            self.assertEqual(json.loads(http('/api/brain/health/export?format=json')['text']), report)
            text = http('/api/brain/health/export?format=markdown')['text']
            self.assertIn('活跃记忆变化 2', text)
        self.assertEqual(self.before_db_bytes, self.db_path.read_bytes())

    def test_health_scan_reports_incomplete_instead_of_passing_unexecuted_checks(self):
        calls = {'n': 0}
        real_guard = brain_health._guard

        def guard(deadline):
            calls['n'] += 1
            if calls['n'] >= 2:
                raise brain_health._ScanTimeout
            return real_guard(deadline)

        with patch.object(brain_health, '_guard', guard):
            report = brain_health.run_health_scan(self.data_root, 'peter', self.db_path, persist=False)
        self.assertTrue(report['incomplete'])
        self.assertTrue(report['timed_out'])
        self.assertIn('H-T', [check['id'] for check in report['checks']])
        self.assertEqual('incomplete', report['summary']['status'])
        self.assertTrue(report['skipped_checks'])
        self.assertFalse(set(report['completed_checks']) & set(report['skipped_checks']))
        self.assertNotIn('H-2', report['completed_checks'])

    def test_missing_database_scan_replaces_a_stale_healthy_report(self):
        reports = self.role_dir / 'health-reports'
        reports.mkdir()
        (reports / 'latest.json').write_text(json.dumps(
            {'schema_version': 1, 'summary': {'status': 'good'}, 'checks': []}), encoding='utf-8')
        brain_health.run_health_scan(self.data_root, 'peter', self.role_dir / 'missing.db')
        latest = json.loads((reports / 'latest.json').read_text(encoding='utf-8'))
        self.assertEqual('H-0', latest['checks'][0]['id'])
        self.assertFalse(latest['incomplete'])

    def test_health_scan_reports_storage_failure_instead_of_success(self):
        reports = self.role_dir / 'health-reports'
        reports.mkdir()
        (reports / 'latest.json').mkdir()  # replacing the report must fail loudly
        response = self.req._post_brain_health_scan({})
        status, payload = response.status_code, json.loads(response.body)
        self.assertEqual(500, status)
        self.assertIn('保存', payload['error'])

    def test_library_hydrates_stage_reasons_and_stories_for_page_ids(self):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE memories SET why_remembered='' WHERE id='m1'")
            conn.execute("UPDATE events SET story='Full narrative for the chosen card.' WHERE event_id='ev1'")
            conn.execute("INSERT INTO event_stages(stage_id,event_id,state,ord,payload_json) "
                         "VALUES('s1','ev1','committed',1,?)", (json.dumps({'why': 'Copper motivation'}),))
            conn.executemany("INSERT INTO memories(id,title,created,type,bucket,body) VALUES"
                             "(?,?,'2025-01-01','memory','dynamic','Short index')",
                             [(f'm{i}', str(i)) for i in range(2, 32)])
            conn.executemany("INSERT INTO events(event_id,memory_id,status,story) VALUES(?,?,'active','Other narrative')",
                             [(f'ev{i}', f'm{i}') for i in range(2, 32)])
        with self.library_reads() as queries:
            listed = self.get('/api/memory/library?sort=created&limit=1')['items'][0]
        self.assertEqual((listed['body_exact'], listed['why']), ('Full narrative for the chosen card.', 'Copper motivation'))
        reason_query = next(q for q in queries if 'FROM event_stages WHERE event_id=p.value' in q)
        story_query = next(q for q in queries if 'SELECT memory_id,event_id' in q and 'story' in q)
        self.assertIn('["ev1"]', reason_query)
        self.assertIn('["m1"]', story_query)
        self.assertEqual(self.get('/api/memory/library?q=copper')['items'][0]['memory_id'], 'm1')

    def test_growth_analysis_lifecycle_and_invalid_tx_filtering(self):
        from datetime import date, timedelta

        today = date.today()
        yesterday = today - timedelta(days=1)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executemany(
                "INSERT INTO memories(id,title,created,type,bucket,body,is_deleted) VALUES(?,?,?,'fact',?,'正文',?)",
                [('m_del', '已删记忆', f'{yesterday}T10:00:00+08:00', 'dynamic', 1),
                 ('m_arch', '归档记忆', f'{yesterday}T11:00:00+08:00', 'archive', 0)])
            db.executemany(
                "INSERT INTO write_journal(time,operation,memory_id,detail_json,status) VALUES(?,?,?,'{}',?)",
                [(f'{today}T{at}:00+08:00', operation, mid, status) for at, operation, mid, status in (
                    ('09:00', 'archive', 'm_arch', 'ok'), ('09:30', 'restore', 'm1', 'ok'),
                    ('10:00', 'delete', 'm_del', 'ok'), ('10:30', 'archive', 'm1', 'failed'))])

        summary = brain_p4_api.growth_analysis(self.hub, range_key='7d')['summary']
        self.assertEqual(summary['total_created'], 3)
        for state in ('total_active', 'total_archived', 'total_deleted',
                      'actual_archived', 'actual_restored', 'actual_deleted'):
            self.assertEqual(summary[state], 1, state)
        self.assertFalse(summary['history_incomplete'])
        self.assertEqual(summary['net_growth'], summary['actual_added'] - 1)

    def test_growth_report_no_silent_truncation_and_event_only_day_and_health_date_match(self):
        from datetime import datetime
        today = datetime.now().date().strftime('%Y-%m-%d')
        long_body = '这是一段超过六百字的长记忆正文。' * 50  # > 700 chars
        conn = sqlite3.connect(str(self.db_path))
        for i in range(25):
            conn.execute(
                "INSERT INTO memories(id, title, created, type, bucket, body) VALUES(?, ?, ?, 'fact', 'dynamic', ?)",
                (f'm_bulk_{i:02d}', f'批量记忆_{i:02d}', f'{today}T10:{i:02d}:00+08:00', long_body if i == 0 else f'正文{i}'),
            )
        conn.execute(
            "INSERT INTO event_ledger(ledger_seq, kind, source_file, source_seq, at, event_id, stage_id, memory_id, payload_json) "
            "VALUES(10, 'event-update', 'events.jsonl', 10, ?, 'ev1', 'st_9', 'm1', '{\"title\":\"旧书店避雨\",\"summary\":\"补充阶段\"}')",
            (f'{today}T18:00:00+08:00',),
        )
        conn.commit()
        conn.close()

        # Run a health scan with a DIFFERENT date range to verify mismatch warning
        brain_health.run_health_scan(self.data_root, 'peter', self.db_path, from_date='2026-01-01', to_date='2026-01-07')

        rep_full = brain_p4_api.generate_growth_report(
            self.hub, from_date=today, to_date=today, include_content=True, include_health=True, fmt='full',
        )
        md = rep_full['markdown']
        self.assertIn('批量记忆_24', md)  # > 20 items not truncated
        self.assertIn(long_body, md)     # > 600 chars not truncated
        self.assertIn('ev1', md)
        self.assertIn('日期范围不匹配', md)
        self.assertIn('关注', md)

        # include_content=False still retains non-content technical diagnostic details
        rep_no_content = brain_p4_api.generate_growth_report(
            self.hub, from_date=today, to_date=today, include_content=False, include_health=False, fmt='full',
        )
        self.assertIn('m_bulk_24', rep_no_content['markdown'])
        self.assertNotIn(long_body, rep_no_content['markdown'])

    def test_recall_turns_over_100_direct_report_and_missing_evidence_and_costs_amount(self):
        requests = self.role_dir / 'request-snapshots'
        requests.mkdir()
        for i in range(120):
            row = {
                'request_id': f'req_{i:03d}',
                'time': f'2026-11-25T10:{i // 60:02d}:{i % 60:02d}+08:00',
                'model': 'gemini-2.5-pro',
                'purpose': 'chat',
                'user_preview': f'test question {i}',
            }
            if i:
                row['recall'] = {
                    'injected': [{'memory_id': 'm1', 'title': 'bookshop'}],
                    'candidates': [{'memory_id': 'm1', 'title': 'bookshop'}, {'memory_id': 'm2', 'title': 'park'}],
                }
            (requests / f'req_{i:03d}.0.json').write_text(json.dumps(row, indent=2), encoding='utf-8')

        payload = self.get('/api/brain/recall-turns?page=1&limit=20')
        self.assertEqual(121, payload['total'])
        self.assertEqual('req_1', payload['items'][0]['request_id'])
        self.assertEqual('req_119', payload['items'][1]['request_id'])

        with (self.data_root / 'costs.jsonl').open('w', encoding='utf-8') as fh:
            fh.write(json.dumps({'id': 'req_000', 'type': 'settle', 'amount': 0.0456}, ensure_ascii=False) + '\n')

        # Direct lookup for req_000 (which is #120 in reverse-time order, beyond page 1 / top 100)
        rep = recall_reports.recall_turn_report(self.hub, 'req_000')
        self.assertTrue(rep['ok'])
        turn = rep['turn']
        self.assertIsNone(turn['tokens']['cache_hit'])
        self.assertEqual('missing', turn['recall_evidence_state'])
        self.assertEqual('missing', turn['recall_chain'][0]['state'])
        self.assertAlmostEqual(0.0456, turn['cost_cny'], places=4)
        self.assertIn('未记录', rep['markdown'])
        self.assertIn('召回追踪证据缺失', rep['markdown'])

        # Missing drop_reason must not guess '预算/相关性筛选'
        rep1 = recall_reports.recall_turn_report(self.hub, 'req_001')
        self.assertIn('未记录未入选原因', rep1['markdown'])
        self.assertNotIn('预算/相关性筛选', rep1['markdown'])

    def test_recall_detail_reads_only_this_requests_sent_steps(self):
        snapshots = request_snapshots.folder(self.data_root, 'peter')
        snapshots.mkdir(exist_ok=True)
        step1 = {'step': 1, 'request_id': 'wanted', 'user_preview': 'first sent'}
        (snapshots / 'wanted.01.json').write_text(json.dumps(step1), encoding='utf-8')
        (snapshots / 'wanted.02.json').write_text(
            json.dumps({**step1, 'step': 2, 'user_preview': 'last sent'}), encoding='utf-8')
        (snapshots / 'wanted.03.json').write_text(
            json.dumps({**step1, 'step': 3, 'sent': False, 'user_preview': 'never sent'}), encoding='utf-8')
        (snapshots / 'wanted.04.json').write_text('[1]', encoding='utf-8')
        (snapshots / 'unrelated.01.json').write_text(json.dumps(step1), encoding='utf-8')
        with patch.object(request_snapshots, '_read', wraps=request_snapshots._read) as reads:
            report = recall_reports.recall_turn_report(self.hub, 'wanted')
        self.assertTrue(report['ok'])
        self.assertEqual(report['turn']['summary'], 'last sent')
        self.assertTrue(all(call.args[0].name.startswith('wanted.') for call in reads.call_args_list))
        self.assertFalse(recall_reports.recall_turn_report(self.hub, 'w*')['ok'])

    def test_layer_toggle_persistence_and_shared_budget_consistency(self):
        for layer, enabled in (('association', True), ('experience', False)):
            with self.subTest(layer=layer):
                result = brain_p4_api.toggle_layer(self.hub, layer, enabled)
                self.assertFalse(result['ok'])
                self.assertEqual(503, result['status_code'])
        self.assertFalse((self.role_dir / 'brain-layer-switches.json').exists())
        # When memory.set_association_enabled is present, it persists through the real authority.
        self.hub.chat.memory = SimpleNamespace(set_association_enabled=lambda enabled: {
            'enabled': bool(enabled), 'effective_mode': 'auto', 'persistence_path': 'recall-rotation.json',
        })
        res_real = brain_p4_api.toggle_layer(self.hub, 'association', True)
        self.assertTrue(res_real['ok'])
        self.assertTrue(res_real['persisted'])

        # The view uses actual admission bytes even without the text, not a recount of visible rows.
        from veil.brain.learned_context import LearnedContext

        profile = LearnedContext(self.data_root, self.hub.chat.cfg.id,
                                 {'file': 'learned-context.json', 'max_bytes': 4000})
        texts = ('事实A', '成长B', '待办中', '关系1')
        profile.save_section('facts', texts[0])
        profile.save_section('growth', texts[1])
        profile.save_ongoing([{'id': 'open', 'text': texts[2], 'status': 'active'},
                              {'id': 'closed', 'text': 'closed', 'status': 'completed'}])
        profile.save_relationship([{'id': 'relation', 'text': texts[3], 'status': 'confirmed', 'source': 'user'}])
        self.hub.chat.profile = profile
        layer = next(x for x in self.get('/api/brain/overview')['layers'] if x['id'] == 'cognition')
        self.assertIn(f"{sum(len(t.encode()) for t in texts)} / {profile.max_bytes}", layer['detail'])
        self.assertEqual(dict(zip(('facts', 'growth', 'ongoing', 'relationship'),
                                  (len(text.encode('utf-8')) for text in texts))),
                         {k: v['used_bytes'] for k, v in profile.section_budget_status()['sections'].items()})
        # Strictly read-only DB invariant still holds
        self.assertEqual(self.before_db_bytes, self.db_path.read_bytes())

    def test_recall_report_uses_received_ids_even_when_a_turn_rolls_back(self):
        debug = {'request_id': 'receipt', 'ombre': ['one', 'two'], 'vector': ['two'], 'injected': ['one'],
                 'budget': {'memory_used': 32}, 'relationship_base': {'injected_items': 0, 'items': ['old']},
                 'lifecycle': {'received': [], 'rolled_back': True, 'delivered': False}}
        path = self.data_root / self.hub.chat.cfg.id / 'recall-diagnostics.jsonl'
        path.write_text(json.dumps(debug), encoding='utf-8')
        report = recall_reports.recall_turn_report(self.hub, 'receipt')
        self.assertEqual(report['turn']['injected'], [])
        self.assertFalse(report['turn']['has_actual_hit'])
        self.assertIn('已回滚', report['markdown'])
        debug['lifecycle']['received'] = ['two']
        path.write_text(json.dumps(debug), encoding='utf-8')
        report = recall_reports.recall_turn_report(self.hub, 'receipt')
        self.assertIn('最终注入记忆：two', report['markdown'])
        self.assertEqual(report['turn']['tokens']['memory_tokens'], 32)
        self.assertEqual(report['turn']['dropped_candidates'], [{'id': 'one'}])

    def test_recall_report_uses_real_retrieval_not_retired_vector_stage(self):
        debug = {'request_id': 'current', 'retrieval': {'backend': 'brain', 'count': 2, 'ids': ['one', 'two']},
                 'lifecycle': {'received': [], 'delivered': True}}
        path = self.role_dir / 'recall-diagnostics.jsonl'
        path.write_text(json.dumps(debug), encoding='utf-8')
        turn = self.get('/api/brain/recall-report?request_id=current')['turn']
        stages = {stage['key']: stage for stage in turn['recall_chain']}
        self.assertEqual(stages['retrieval']['count'], 2)
        self.assertNotIn('vector', stages)
        self.assertEqual(turn['candidates'], [{'id': 'one'}, {'id': 'two'}])
        self.assertFalse(turn['has_actual_hit'])
        debug['retrieval'] = {'backend': 'brain', 'failed': 'OSError'}
        path.write_text(json.dumps(debug), encoding='utf-8')
        turn = self.get('/api/brain/recall-report?request_id=current')['turn']
        self.assertEqual(turn['recall_chain'][-1]['state'], 'failed')
        self.assertFalse(turn['has_actual_hit'])

    def test_corrupt_recall_log_does_not_return_success_or_empty_history(self):
        context = self.data_root / self.hub.chat.cfg.id / 'context-log.jsonl'
        context.write_text('{"request_id":"old"}\nnot-json\n', encoding='utf-8')
        payload = self.get('/api/brain/recall-turns', 503)
        self.assertIn('context-log.jsonl', payload['error'])

    def test_pr459_review_threads_validation_events_and_removed_short_notes_layer(self):
        # 1. Invalid pagination params return 400 instead of raising ValueError
        payload = self.get('/api/brain/recall-turns?page=abc&limit=xyz', 400)
        self.assertIn('整数', payload['error'])

        payload = self.get('/api/brain/growth?range=custom&from_date=2020-01-01&to_date=2026-11-27')
        summary = payload['summary']
        self.assertEqual((summary['from_date'], summary['to_date']), ('2020-01-01', '2026-11-27'))
        self.assertLess(len(payload['days']), 366)
        self.assertEqual(summary['events_created'], sum(row['events_created'] for row in payload['days']))
        self.assertGreater(summary['events_created'], 0)

        # 3. Event with first_at is counted in growth_analysis and day_changes
        res = brain_p4_api.growth_analysis(self.hub, range_key='custom', from_date='2026-11-25', to_date='2026-11-25')
        self.assertEqual(1, res['summary']['events_created'])
        dc = brain_p4_api.day_changes(self.hub, '2026-11-25')
        self.assertTrue(any(c.get('event_id') == 'ev1' for c in dc['changes']))

        # 4. Removed legacy layer can no longer be re-enabled through the API.
        self.assertEqual(404, brain_p4_api.toggle_layer(self.hub, 'short_notes', True)['status_code'])
