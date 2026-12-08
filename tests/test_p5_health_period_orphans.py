"""Ticket 461: P5 health inspection — orphans vs dangling, dynamic vector identity, date slices."""
import hashlib
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from veil.brain import brain_health


def _body(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


class HealthPeriodOrphanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'data'
        self.role = self.root / 'peter'
        self.role.mkdir(parents=True)
        self.db = self.role / 'brain.db'
        conn = sqlite3.connect(str(self.db))
        conn.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE memories(
            id TEXT PRIMARY KEY, title TEXT, name TEXT, created TEXT, bucket TEXT,
            type TEXT, importance INTEGER, pinned INTEGER, vector_state TEXT,
            is_tombstone INTEGER DEFAULT 0, is_deleted INTEGER DEFAULT 0,
            body TEXT, body_sha256 TEXT, raw_markdown TEXT, why_remembered TEXT
        );
        CREATE TABLE sidecar_state(memory_id TEXT PRIMARY KEY, locked INTEGER, links_json TEXT,
            sources_json TEXT, merged_into TEXT);
        CREATE TABLE versions(seq INTEGER PRIMARY KEY AUTOINCREMENT, memory_id TEXT,
            time TEXT, old_content TEXT);
        CREATE TABLE vectors(memory_id TEXT PRIMARY KEY, dim INTEGER, content_hash TEXT, vector BLOB);
        CREATE TABLE tombstones(memory_id TEXT PRIMARY KEY, deleted_at TEXT);
        CREATE TABLE events(event_id TEXT PRIMARY KEY, title TEXT, first_at TEXT, last_at TEXT,
            memory_id TEXT, payload_json TEXT);
        CREATE TABLE event_sources(event_id TEXT, ord INTEGER, memory_id TEXT);
        CREATE TABLE event_stages(stage_id TEXT PRIMARY KEY, event_id TEXT, at TEXT);
        CREATE TABLE event_ledger(id INTEGER PRIMARY KEY AUTOINCREMENT, ledger_seq INTEGER,
            kind TEXT, event_id TEXT, payload_json TEXT);
        CREATE TABLE quotes(memory_id TEXT, ord INTEGER, speaker TEXT, text TEXT);
        CREATE TABLE sources(memory_id TEXT, ord INTEGER, kind TEXT, ref TEXT, status TEXT);
        CREATE TABLE relations(memory_id TEXT, ord INTEGER, target_id TEXT, type TEXT);
        """)
        conn.commit()
        conn.close()

    def add_memory(self, mid, created, body, *, bucket='dynamic', vector_state='ready', title=None):
        conn = sqlite3.connect(str(self.db))
        conn.execute(
            "INSERT INTO memories(id, title, created, bucket, type, importance, pinned, vector_state, "
            "body, body_sha256, raw_markdown) VALUES(?,?,?,?, 'fact', 5, 0,?,?,?,?)",
            (mid, title or mid, created, bucket, vector_state, body, _body(body), body))
        conn.commit()
        conn.close()

    def add_vector(self, mid, dim, *, fill=0.1):
        import array
        conn = sqlite3.connect(str(self.db))
        conn.execute("INSERT INTO vectors(memory_id, dim, content_hash, vector) VALUES(?,?,NULL,?)",
                     (mid, dim, array.array('f', [fill] * dim).tobytes()))
        conn.commit()
        conn.close()

    def run_scan(self, **kwargs):
        return brain_health.run_health_scan(self.root, 'peter', self.db, persist=False, **kwargs)

    def check(self, report, cid):
        return next(row for row in report['checks'] if row['id'] == cid)

    def test_isolated_records_are_reported_separately_from_dangling_refs(self):
        self.add_memory('m_iso', '2026-11-20T10:00:00+08:00', '一条没有事件、来源与引述的记忆。')
        self.add_memory('m_link', '2026-11-20T11:00:00+08:00', '一条带事件的记忆。')
        conn = sqlite3.connect(str(self.db))
        conn.execute("INSERT INTO sidecar_state VALUES('m_link', 0, '[\"gone\"]', '[]', NULL)")
        conn.execute("INSERT INTO events VALUES('ev_link', '带事件的记忆', '2026-11-20', '2026-11-20', 'm_link', '{}')")
        conn.execute("INSERT INTO event_stages VALUES('st1', 'ev_link', '2026-11-20T11:05:00')")
        conn.execute("INSERT INTO events VALUES('ev_iso', '孤立事件', '2026-11-21', '2026-11-21', NULL, '{}')")
        conn.commit()
        conn.close()
        before = self.db.read_bytes()
        report = self.run_scan()
        check = self.check(report, 'H-3')
        self.assertEqual('warn', check['severity'])
        self.assertEqual(1, check['counts']['dangling'])
        self.assertEqual(1, check['counts']['unlinked_memories'])
        self.assertEqual(1, check['counts']['unlinked_events'])
        categories = {ev.get('category') for ev in check['evidences']}
        self.assertEqual({'dangling', 'unlinked'}, categories)
        self.assertTrue(all(ev.get('basis') for ev in check['evidences']))
        self.assertEqual('unlinked', next(ev for ev in check['evidences'] if ev.get('memId') == 'm_iso')['category'])
        self.assertEqual('unlinked', next(ev for ev in check['evidences'] if ev.get('eventId') == 'ev_iso')['category'])
        self.assertEqual(before, self.db.read_bytes())  # strictly read-only

    def test_vector_identity_uses_stored_dimensions_and_model_not_1024(self):
        self.add_memory('m1', '2026-11-20T10:00:00+08:00', '768 维记忆正文。')
        self.add_vector('m1', 768)
        conn = sqlite3.connect(str(self.db))
        conn.execute("INSERT INTO meta VALUES('embedding_model', 'emb-768')")
        conn.commit()
        conn.close()
        report = self.run_scan(configured_embedding_model='emb-768')
        check = self.check(report, 'H-7')
        self.assertEqual('good', check['severity'])
        self.assertEqual({'768': 1}, report['stats']['vector_dimensions'])
        self.assertFalse(check['vector_identity']['mixed_dimensions'])
        self.assertNotIn('1024', json.dumps(check, ensure_ascii=False))
        self.assertEqual('emb-768', report['stats']['embedding_model'])

    def test_mixed_dimension_and_model_mismatch_are_explained_without_false_1024_claim(self):
        self.add_memory('m1', '2026-11-20T10:00:00+08:00', '旧模型向量。')
        self.add_memory('m2', '2026-11-20T11:00:00+08:00', '新模型向量。')
        self.add_vector('m1', 768)
        self.add_vector('m2', 1536)
        conn = sqlite3.connect(str(self.db))
        conn.execute("INSERT INTO meta VALUES('embedding_model', 'emb-old')")
        conn.commit()
        conn.close()
        report = self.run_scan(configured_embedding_model='emb-new')
        check = self.check(report, 'H-7')
        self.assertEqual('warn', check['severity'])
        notes = ' '.join(ev['note'] for ev in check['evidences'])
        self.assertIn('维度', notes)
        self.assertIn('1536', notes)
        self.assertIn('模型身份不一致', notes)
        self.assertNotIn('≠ 1024', json.dumps(report, ensure_ascii=False))

    def test_vector_bytes_mismatch_is_reported_against_its_own_dimension(self):
        self.add_memory('m1', '2026-11-20T10:00:00+08:00', '字节数不符。')
        conn = sqlite3.connect(str(self.db))
        conn.execute("INSERT INTO vectors(memory_id, dim, content_hash, vector) VALUES('m1', 768, ?, ?)",
                     (_body('x'), b'\x00' * 512))
        conn.commit()
        conn.close()
        report = self.run_scan()
        notes = ' '.join(ev['note'] for ev in self.check(report, 'H-7')['evidences'])
        self.assertIn('512', notes)
        self.assertIn('768', notes)

    def test_scan_without_range_keeps_period_not_requested(self):
        self.add_memory('m1', '2026-11-10T10:00:00+08:00', '记忆正文。')
        report = self.run_scan()
        self.assertFalse(report['period']['requested'])
        self.assertEqual('not_requested', report['period']['status'])
        self.assertEqual('current', self.check(report, 'H-1')['scope'])
        self.assertEqual('全库当前', report['scope']['label'])

    def test_event_sources_and_sidecar_sources_are_links(self):
        self.add_memory('m_evt', '2026-11-20T10:00:00+08:00', '只通过事件来源关联的记忆。')
        self.add_memory('m_side', '2026-11-20T11:00:00+08:00', '只通过 sidecar 来源关联的记忆。')
        conn = sqlite3.connect(str(self.db))
        conn.execute("INSERT INTO events VALUES('ev_src', '来源事件', '2026-11-20', '2026-11-20', NULL, '{}')")
        conn.execute("INSERT INTO event_sources VALUES('ev_src', 0, 'm_evt')")
        conn.execute("INSERT INTO sidecar_state VALUES('m_side', 0, '[]', ?, NULL)",
                     (json.dumps(['chat:u1']),))
        conn.commit()
        conn.close()
        check = self.check(self.run_scan(), 'H-3')
        linked = {ev.get('memId') for ev in check['evidences'] if ev.get('category') == 'unlinked'}
        self.assertNotIn('m_evt', linked)
        self.assertNotIn('m_side', linked)
        self.assertEqual(0, check['counts']['unlinked_memories'])
        self.assertEqual(0, check['counts']['unlinked_events'])

    def test_scheduler_tick_persists_error_and_ok_status(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        hub = SimpleNamespace(
            stopped=False, busy=False, data_root=self.root,
            chat=SimpleNamespace(
                cfg=SimpleNamespace(id='peter', autonomy={}),
                store=SimpleNamespace(root=self.root),
                memory=None, experience=None,
            ),
        )
        brain_health.save_health_settings(self.root, 'peter', {
            'enabled': True, 'schedule': 'every_6h', 'idle_only': True,
        })
        with patch.object(brain_health, 'run_health_scan', side_effect=RuntimeError('disk full')):
            _ts, ran = brain_health._run_health_scheduler_tick(hub, 0.0)
        self.assertFalse(ran)
        err_status = brain_health.load_scheduler_status(self.root, 'peter')
        self.assertEqual(err_status['status'], 'error')
        self.assertEqual(err_status['error_type'], 'RuntimeError')
        self.assertIn('disk full', err_status['detail'])

        with patch.object(brain_health, 'run_health_scan', return_value={'incomplete': True}) as scan:
            # Process restart resets the in-memory timestamp, but does not refill the scan allowance.
            for _ in range(4):
                self.assertFalse(brain_health._run_health_scheduler_tick(hub, 0.0)[1])
            scan.assert_not_called()
            future = datetime.now() + timedelta(hours=6, seconds=1)
            with patch.object(brain_health, 'datetime', wraps=datetime) as clock:
                clock.now.return_value = future
                self.assertTrue(brain_health._run_health_scheduler_tick(hub, 0.0)[1])
                self.assertFalse(brain_health._run_health_scheduler_tick(hub, 0.0)[1])
            scan.assert_called_once()
        ok_status = brain_health.load_scheduler_status(self.root, 'peter')
        self.assertEqual(ok_status['status'], 'ok')


if __name__ == '__main__':
    unittest.main()
