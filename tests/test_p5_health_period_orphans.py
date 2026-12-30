"""Ticket 461: P5 health inspection — orphans vs dangling, dynamic vector identity, date slices."""
import hashlib
from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from test_p4_p5_brain_routes import create_legacy_schema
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
        create_legacy_schema(conn)
        conn.executescript("""
        CREATE TABLE event_sources(event_id TEXT, ord INTEGER, memory_id TEXT);
        CREATE TABLE quotes(memory_id TEXT, ord INTEGER, speaker TEXT, text TEXT);
        CREATE TABLE sources(memory_id TEXT, ord INTEGER, kind TEXT, ref TEXT, status TEXT);
        """)
        conn.commit()
        conn.close()

    def sql(self, *writes):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            for statement in writes:
                args = statement if isinstance(statement, tuple) else (statement,)
                conn.execute(*args)

    def add_memory(self, mid, created, body, *, bucket='dynamic', vector_state='ready', title=None):
        self.sql((
            "INSERT INTO memories(id, title, created, bucket, type, importance, pinned, vector_state, "
            "body, body_sha256, raw_markdown) VALUES(?,?,?,?, 'fact', 5, 0,?,?,?,?)",
            (mid, title or mid, created, bucket, vector_state, body, _body(body), body),
        ))

    def add_vector(self, mid, dim):
        import array
        self.sql(("INSERT INTO vectors(memory_id, dim, content_hash, vector) VALUES(?,?,NULL,?)",
                  (mid, dim, array.array('f', [0.1] * dim).tobytes())))

    def write_rows(self, name, rows):
        path = self.role / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')

    def run_scan(self, **kwargs):
        return brain_health.run_health_scan(self.root, 'peter', self.db, persist=False, **kwargs)

    def check(self, report, cid):
        return next(row for row in report['checks'] if row['id'] == cid)

    def test_tombstone_count_handles_empty_populated_and_missing_table(self):
        self.assertEqual(self.run_scan()['stats']['tombstones'], 0)
        db = sqlite3.connect(self.db)
        try:
            db.executemany('INSERT INTO tombstones(memory_id,deleted_at) VALUES(?, ?)',
                           [(f'gone-{i}', '2026-11-20') for i in range(300)])
            db.commit()
            self.assertEqual(self.run_scan()['stats']['tombstones'], 300)
            db.execute('DROP TABLE tombstones')
            db.commit()
            self.assertEqual(self.run_scan()['stats']['tombstones'], 0)
        finally:
            db.close()

    def test_event_timeline_timeout_keeps_completed_link_findings(self):
        from veil.brain import health_checks
        checks = []

        def timeout_at_timeline(_deadline):
            if checks:
                raise health_checks._ScanTimeout

        row = {'event_id': 'event-1', 'title': 'Fictional', 'memory_id': 'missing',
               'first_at': '', 'last_at': '', 'payload_json': '{}'}
        with mock.patch.object(health_checks, '_guard', side_effect=timeout_at_timeline):
            with self.assertRaises(health_checks._ScanTimeout):
                health_checks._check_events(None, set(), checks, set(), [row], 1, False, 0)
        self.assertEqual([x['id'] for x in checks], ['H-4'])
        self.assertEqual(checks[0]['evidences'][0]['eventId'], 'event-1')

    def test_isolated_records_are_distinct_from_dangling_refs_and_linked_sources(self):
        for memory, body in (
            ('m_iso', '一条没有事件、来源与引述的记忆。'), ('m_link', '一条带事件的记忆。'),
            ('m_evt', '只通过事件来源关联。'), ('m_side', '只通过 sidecar 来源关联。'),
        ):
            self.add_memory(memory, '2026-11-20T10:00:00+08:00', body)
        self.sql(
            "INSERT INTO relations VALUES('m_link',0,'gone','continuation')",
            "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json,merged_into) VALUES('m_link',0,'[]','[]',NULL)",
            "INSERT INTO events(event_id,title,first_at,last_at,memory_id,payload_json) VALUES('ev_link', '带事件的记忆', '2026-11-20', '2026-11-20', 'm_link', '{}')",
            "INSERT INTO event_stages(stage_id,event_id,at) VALUES('st1', 'ev_link', '2026-11-20T11:05:00')",
            "INSERT INTO events(event_id,title,first_at,last_at,memory_id,payload_json) VALUES('ev_iso', '孤立事件', '2026-11-21', '2026-11-21', NULL, '{}')",
            "INSERT INTO event_sources VALUES('ev_link', 0, 'm_evt')",
            ("INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json,merged_into) VALUES('m_side', 0, '[]', ?, NULL)", (json.dumps(['chat:u1']),)),
        )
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

    def test_effective_stories_drive_health_not_archived_or_active_projections(self):
        from veil.brain.storage.brain_read import effective_memory_body

        for mid, projected, story, bucket in (
            ('one', 'same index', 'First current story', 'dynamic'),
            ('two', 'same index', 'Different story', 'dynamic'),
            ('three', 'different index', 'First current story', 'dynamic'),
            ('four', 'archived original', 'Long superseded event story', 'archive'),
        ):
            self.add_memory(mid, '2026-12-29', projected, bucket=bucket)
            self.sql(("INSERT INTO events(event_id,memory_id,status,story,payload_json) VALUES(?,?,'open',?,'{}')",
                      ('event-' + mid, mid, story)))
        with closing(sqlite3.connect(self.db)) as db:
            size = sum(len(effective_memory_body(db, mid, body, archived=bucket == 'archive'))
                       for mid, body, bucket in db.execute('SELECT id,body,bucket FROM memories'))
        report = self.run_scan(from_date='2026-12-29', to_date='2026-12-29')
        self.assertIn(f'累计有效正文 {size} 字', self.check(report, 'H-1')['impact'])
        self.assertEqual(self.check(report, 'H-2')['evidences'][0]['memId'], 'one')
        self.assertEqual([e['label'] for e in report['period']['duplicates']['evidences']], ['one / three'])
        self.assertEqual(self.check(report, 'H-6')['severity'], 'good')

    def test_native_source_receipts_and_exact_chat_evidence_total(self):
        from veil.brain.storage.brain_writer import add_source

        self.add_memory('native', '2026-12-29', 'Standalone card with a chat source.')
        with closing(sqlite3.connect(self.db)) as db, db:
            add_source(db, 'native', 'chat', '2026-12-29')
            db.executemany("INSERT INTO event_ledger(kind,payload_json) VALUES('stage-evidence',?)",
                           (('{"kind":"chat"}',) for _ in range(20001)))
        report = self.run_scan()
        self.assertEqual(self.check(report, 'H-3')['counts']['unlinked_memories'], 0)
        self.assertIn('共 20001 条（chat 证据 20001 条）', self.check(report, 'H-4')['impact'])

    def test_vector_audit_uses_stored_model_and_dimensions_then_detects_mixed_and_damaged_vectors(self):
        self.add_memory('m1', '2026-11-20T10:00:00+08:00', '768 维记忆正文。')
        self.add_vector('m1', 768)
        self.sql("INSERT INTO meta VALUES('embedding_model', 'emb-768')")
        report = self.run_scan(configured_embedding_model='emb-768')
        check = self.check(report, 'H-7')
        self.assertEqual(check['severity'], 'good')
        self.assertEqual(report['stats']['vector_dimensions'], {'768': 1})
        self.assertEqual(report['stats']['embedding_model'], 'emb-768')
        self.assertFalse(check['vector_identity']['mixed_dimensions'])
        self.assertNotIn('1024', json.dumps(check, ensure_ascii=False))

        self.add_memory('m2', '2026-11-20T11:00:00+08:00', '新模型向量。')
        self.add_vector('m2', 1536)
        report = self.run_scan(configured_embedding_model='emb-new')
        check = self.check(report, 'H-7')
        self.assertEqual(check['severity'], 'warn')
        notes = ' '.join(ev['note'] for ev in check['evidences'])
        for marker in ('维度', '1536', '模型身份不一致'):
            self.assertIn(marker, notes)
        self.assertNotIn('≠ 1024', json.dumps(report, ensure_ascii=False))

        self.sql("DELETE FROM vectors WHERE memory_id='m2'",
                 ("UPDATE vectors SET vector=? WHERE memory_id='m1'", (b'\x00' * 512,)))
        check = self.check(self.run_scan(), 'H-7')
        self.assertIn('向量字节数 512 与记录维度 768 不符',
                      ' '.join(ev['note'] for ev in check['evidences']))

    def test_invalid_stored_dimension_is_reported_in_both_scopes(self):
        self.add_memory('m1', '2026-11-20T10:00:00+08:00', '维度字段无效。')
        self.sql("INSERT INTO vectors VALUES ('m1', 'broken', NULL, x'00000000')")
        before = self.db.read_bytes()
        report = self.run_scan(from_date='2026-11-20', to_date='2026-11-20')
        current = self.check(report, 'H-7')
        dated = report['period']['index_anomalies']
        self.assertEqual('warn', current['severity'])
        self.assertEqual(1, dated['count'])
        self.assertEqual(current['evidences'], dated['evidences'])
        self.assertEqual(before, self.db.read_bytes())

    def test_corrupt_database_is_not_created_or_reported_healthy(self):
        damaged = b'not a database' * 100
        self.db.write_bytes(damaged)
        with self.assertRaises(sqlite3.DatabaseError):
            self.run_scan()
        self.assertEqual(damaged, self.db.read_bytes())
        self.assertFalse((self.role / 'health-reports').exists())

    def test_period_slice_reports_growth_duplicates_links_and_index(self):
        # In range: duplicate pair, dangling sidecar, pending vector, event with broken link.
        self.add_memory('p_dup1', '2026-11-10T10:00:00+08:00', '同一段重复正文，足够长以避免碎片判断。', vector_state='ready')
        self.add_memory('p_dup2', '2026-11-11T10:00:00+08:00', '同一段重复正文，足够长以避免碎片判断。', vector_state='ready')
        self.add_memory('p_frag', '2026-11-12T10:00:00+08:00', '短短', vector_state='pending')
        self.add_vector('p_dup1', 1024)
        self.add_vector('p_dup2', 1024)
        self.add_memory('outside', '2026-10-01T10:00:00+08:00', '范围外的记忆。', vector_state='ready')
        self.add_vector('outside', 1024)
        self.add_memory('gone', '2026-11-12T10:00:00+08:00', '期间创建，后来删除。')
        self.sql("UPDATE memories SET is_deleted=1 WHERE id='gone'")
        self.sql(
            "INSERT INTO relations VALUES('p_dup1',0,'missing_target','continuation')",
            "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json,merged_into) VALUES('p_dup1',0,'[]','[]',NULL)",
            "INSERT INTO events(event_id,title,first_at,last_at,memory_id,payload_json) VALUES('ev_bad', '期间事件', '2026-11-13', '2026-11-13', 'deleted_mem', '{}')",
            "INSERT INTO event_stages(stage_id,event_id,at) VALUES('st_bad', 'ev_bad', '2026-11-13T10:00:00')",
            "INSERT INTO versions(memory_id, time, old_content) VALUES('p_dup1', '2026-11-13T10:00:00+08:00', '旧')",
        )
        from veil.brain.learned_context import LearnedContext
        profile = LearnedContext(self.root, 'peter', {'file': 'learned-context.json'})
        profile.read()
        with profile._storage(writing=True) as db:
            db.execute('INSERT INTO revisions(change) VALUES(?)', (json.dumps({'time': '2026-11-14T10:00:00+08:00', 'tool': 'save_facts'}),))
        # Health uses SQLite and ignores the old source.
        self.write_rows('learned-context.versions.jsonl', [])
        report = self.run_scan(from_date='2026-11-10', to_date='2026-11-20')
        period = report['period']
        self.assertTrue(period['requested'])
        self.assertEqual('available', period['status'])
        self.assertEqual(4, period['growth']['memories_created'])
        self.assertEqual(1, period['coverage']['events_checked'])
        self.assertEqual(1, self.check(report, 'H-4')['period']['dangling'])
        self.assertEqual(600, self.check(report, 'H-8')['retention']['context']['limit'])
        self.assertEqual(1, period['growth']['events_created'])
        self.assertEqual(1, period['growth']['versions'])
        self.assertEqual(1, period['growth']['learned_context_changes'])
        self.assertGreaterEqual(period['duplicates']['count'], 1)
        self.assertNotIn('fragments', period)
        self.assertGreaterEqual(period['dangling']['count'], 1)
        self.assertGreaterEqual(period['index_anomalies']['count'], 1)
        self.assertFalse(period['historical_state']['available'])
        self.assertEqual('no_snapshot_in_range', period['historical_state']['reason'])
        self.assertEqual('current+range', self.check(report, 'H-1')['scope'])
        self.assertEqual('range', self.check(report, 'H-8')['scope'])
        self.assertEqual('current', self.check(report, 'H-9')['scope'])
        self.assertEqual('全库当前 + 指定期间', report['scope']['label'])
        # The out-of-range memory must not be counted in the period growth.
        self.assertNotIn('outside', json.dumps(period, ensure_ascii=False))
        text = brain_health.export_report(report)
        self.assertIn('指定期间变化', text)
        self.assertIn('历史快照：缺失', text)
        self.assertIn('全库当前状态检查明细', text)
        self.assertNotIn('范围外的记忆。', text)

    def test_health_probe_reports_cache_and_omitted_empty_hint(self):
        rows = [
            {'time': '2026-11-28T09:00:00+08:00', 'request_id': 'r1',
             'kind': 'tool_step_context', 'sent': True, 'actual_input_tokens': 1000,
             'cached_tokens': 700, 'empty_memory_notices_omitted': 0},
            {'time': '2026-11-28T09:00:01+08:00', 'request_id': 'r1',
             'kind': 'tool_step_context', 'sent': True, 'actual_input_tokens': 1100,
             'cached_tokens': 800, 'empty_memory_notices_omitted': 1},
            {'time': '2026-11-28T09:00:02+08:00', 'request_id': 'r1',
             'kind': 'tool_step_context', 'sent': True, 'actual_input_tokens': 500,
             'cached_tokens': 450, 'usage_status': 'unreliable_underreported'},
            {'time': '2026-11-28T09:00:00+08:00', 'request_id': 'r1',
             'kind': 'chat', 'sent': False},
        ]
        self.write_rows('context-log.jsonl', rows)

        impact = self.check(self.run_scan(), 'H-8')['impact']

        self.assertIn('缓存用量已报告 2 次（1500/2100 tokens）', impact)
        self.assertIn('省略空记忆提示 1 块', impact)

    def test_snapshot_tail_counts_valid_records_even_across_long_or_broken_lines(self):
        path = self.role / 'health-reports' / 'health-snapshots.jsonl'
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b'{"day":1}\r\n' + b'x' * 600000 + b'\n{"day":2}\n[]\nbad\n{"day":3}')
        for limit in (2, 3):
            rows, unreadable = brain_health.read_observations(path, limit=limit)
            self.assertFalse(unreadable)
            self.assertEqual([row['day'] for row in rows], [1, 2, 3][-limit:])

    def test_health_range_reads_context_records_beyond_the_latest_600(self):
        rows = [{'time': '2026-11-10T10:00:00+08:00', 'request_id': 'old',
                 'kind': 'chat', 'sent': True, 'actual_input_tokens': 1000,
                 'cached_tokens': 700}]
        for index in range(610):
            rows.append({'time': '2026-11-27T10:00:00+08:00', 'request_id': 'new-%d' % index,
                         'kind': 'chat', 'sent': True, 'actual_input_tokens': 10,
                         'cached_tokens': 5})
        self.write_rows('context-log.jsonl', rows)

        impact = self.check(self.run_scan(from_date='2026-11-10', to_date='2026-11-11'), 'H-8')['impact']

        self.assertIn('实际发送 1 次', impact)
        self.assertIn('缓存用量已报告 1 次（700/1000 tokens）', impact)

    def test_health_probe_marks_h8_unavailable_when_context_log_cannot_be_read(self):
        (self.role / 'context-log.jsonl').write_text('', encoding='utf-8')
        real_open = Path.open

        def failing_open(inner_self, *args, **kwargs):
            if inner_self.name == 'context-log.jsonl':
                raise OSError('fictional permission failure')
            return real_open(inner_self, *args, **kwargs)

        with mock.patch.object(Path, 'open', failing_open):
            report = self.run_scan()

        check = self.check(report, 'H-8')
        self.assertEqual(check['severity'], 'warn')
        self.assertIn('不可用', check['status_label'])
        self.assertIn('context-log.jsonl', check['impact'])
        self.assertNotIn('实际发送 0 次', check['impact'])

    def test_scan_without_range_keeps_period_not_requested(self):
        self.add_memory('m1', '2026-11-10T10:00:00+08:00', '记忆正文。')
        report = self.run_scan()
        self.assertFalse(report['period']['requested'])
        self.assertEqual('not_requested', report['period']['status'])
        self.assertEqual('current', self.check(report, 'H-1')['scope'])
        self.assertEqual('全库当前', report['scope']['label'])

    def test_old_period_snapshot_needs_two_complete_observations_for_a_delta(self):
        older, newer, out_of_range = '2026-01-02', '2026-01-20', '2026-06-01'

        def snapshot(day, count, **extra):
            return {'day': day, 'scanned_at': f'{day}T02:00:00+0800',
                    'active_memories': count, 'events_total': count, **extra}

        path = 'health-reports/health-snapshots.jsonl'
        rows = [snapshot(older, 0, incomplete=True), snapshot(newer, 4)]
        self.write_rows(path, [*rows, *[snapshot(out_of_range, 9)] * 400])
        from veil.brain.learned_context import LearnedContext
        profile = LearnedContext(self.root, 'peter', {'file': 'learned-context.json'})
        with profile._storage(writing=True) as db:
            db.executemany('INSERT INTO revisions(change) VALUES(?)',
                ((json.dumps({'time': f'{stamp}T03:00:00+08:00', 'tool': 'save_facts'}),)
                 for stamp in [older] + [out_of_range] * 20))
        scan = {'from_date': '2026-01-01', 'to_date': '2026-01-31'}
        report = self.run_scan(**scan)
        hist = report['period']['historical_state']
        self.assertTrue(hist['available'])
        self.assertFalse(hist['delta_known'])
        self.assertEqual((hist['observations'], hist['reason']), (1, 'single_complete_snapshot'))
        self.assertIsNone(hist['delta']['active_memories'])
        self.assertEqual(hist['incomplete_snapshots_ignored'], 1)
        self.assertEqual(report['period']['growth']['learned_context_changes'], 1)
        text = brain_health.export_report(report)
        self.assertIn('变化未知', text)
        self.assertNotIn('活跃记忆变化 0', text)

        self.write_rows(path, [*rows, snapshot(newer, 7, scanned_at=f'{newer}T03:00:00+0800'),
                               *[snapshot(out_of_range, 9)] * 400])
        hist = self.run_scan(**scan)['period']['historical_state']
        self.assertTrue(hist['delta_known'])
        self.assertEqual((hist['observations'], hist['incomplete_snapshots_ignored']), (2, 1))
        self.assertEqual(hist['delta']['active_memories'], 3)
        self.assertEqual(hist['delta']['events_total'], 3)

    def test_incomplete_period_export_does_not_print_zeros(self):
        text = brain_health.export_report({
            'summary': {'status_label': '未完成', 'good_count': 0, 'warn_count': 1},
            'from_date': '2026-11-01', 'to_date': '2026-11-02',
            'scope': {'label': '全库当前 + 指定期间'},
            'period': {
                'requested': True, 'status': 'incomplete',
                'growth': {'memories_created': 0, 'events_created': 0, 'event_stages': 0,
                           'versions': 0, 'learned_context_changes': 0},
                'duplicates': {'count': 0}, 'fragments': {'count': 0},
                'dangling': {'count': 0}, 'index_anomalies': {'count': 0},
                'historical_state': {'available': False, 'reason': 'no_snapshot_in_range'},
            },
        })
        self.assertIn('未完成', text)
        self.assertIn('不判断有没有快照', text)
        self.assertNotIn('期间新增记忆：0', text)
        self.assertNotIn('历史快照：缺失', text)


    def _status(self, *, pending=0, needs_review=0, needs_source=0,
                recovered=0, covered=0, historical=0, last_kind='checkpoint'):
        return {
            'enabled': True, 'available': True, 'failures_kept': 20, 'drafts_kept': 10,
            'last': {'kind': last_kind, 'time': '2026-11-29T09:10:00+08:00', 'written': 0,
                     'updated': 0, 'unfixed': 1, 'rejected': 0, 'deferred': 0},
            'recovery': {'pending': pending, 'needs-review': needs_review,
                         'needs-source': needs_source, 'recovered': recovered,
                         'covered': covered, 'historical': historical, 'items': []},
        }

    def test_h8_reads_degraded_and_marks_legacy_judge_reasons_unattributed(self):
        rows = [
            {'time': '2026-11-28T09:00:00+08:00', 'judge': {'status': 'chosen'}},
            {'time': '2026-11-28T09:01:00+08:00',
             'judge': {'status': 'failed', 'reason': 'timeout', 'detail': 'model', 'candidates': 5},
             'degraded': {'stage': 'judge', 'reason': 'timeout', 'detail': 'model'}},
            {'time': '2026-11-28T09:02:00+08:00', 'judge': {'status': 'failed', 'candidates': 0}},
            {'time': '2026-11-28T09:03:00+08:00', 'judge': {'status': 'chosen'},
             'degraded': {'stage': 'judge', 'reason': 'embedding_error', 'detail': 'APITimeoutError'}},
        ]
        self.write_rows('recall-diagnostics.jsonl', rows)
        report = self.run_scan(from_date='2026-11-28', to_date='2026-11-28')
        h8 = self.check(report, 'H-8')
        self.assertEqual('warn', h8['severity'])
        self.assertEqual('3 次运行降级/异常', h8['status_label'])
        self.assertIn('检索降级 2 次', h8['impact'])
        self.assertIn('判官失败 2 次（可归因 1，原因不可考 1）', h8['impact'])
        self.assertEqual({'timeout:model': 1, 'unattributed': 1}, h8['breakdown']['judge'])
        self.assertTrue(h8['runtime']['code_version'])
        self.assertEqual('unattributed', next(item['group'] for item in h8['evidences']
                                              if '原因不可考' in item['label']))

    def test_h8_omits_retired_judge_wording_on_clean_logs(self):
        rows = [
            {'time': '2026-11-28T09:00:00+08:00', 'budget_dropped': 0},
            {'time': '2026-11-28T09:05:00+08:00',
             'degraded': {'stage': 'embedding', 'reason': 'embedding_error', 'detail': 'APITimeoutError'}},
        ]
        self.write_rows('recall-diagnostics.jsonl', rows)
        report = self.run_scan(from_date='2026-11-28', to_date='2026-11-28')
        h8 = self.check(report, 'H-8')
        self.assertEqual('warn', h8['severity'])
        self.assertIn('检索降级 1 次', h8['impact'])
        self.assertNotIn('判官', h8['impact'])
        self.assertNotIn('judge', h8['breakdown'])
        self.assertEqual({'embedding:embedding_error:APITimeoutError': 1}, h8['breakdown']['degraded'])

    def test_h8_keeps_previous_process_failures_as_history_not_current_warning(self):
        rows = [
            {'time': '2026-11-28T09:00:00+08:00',
             'judge': {'status': 'failed', 'reason': 'timeout', 'detail': 'model'}},
            {'time': '2026-12-01T09:01:00+08:00',
             'judge': {'status': 'failed', 'reason': 'request_error'}},
        ]
        self.write_rows('recall-diagnostics.jsonl', rows)

        with mock.patch.object(brain_health, '_PROCESS_STARTED_AT', '2026-12-01T09:00:00+08:00'):
            current = self.check(self.run_scan(), 'H-8')
        self.assertEqual('warn', current['severity'])
        self.assertEqual('1 次运行降级/异常', current['status_label'])
        self.assertIn('当前进程（2026-12-01T09:00:00+08:00 起）运行降级/异常 1 次', current['impact'])

        with mock.patch.object(brain_health, '_PROCESS_STARTED_AT', '2026-12-01T10:00:00+08:00'):
            restarted = self.check(self.run_scan(), 'H-8')
        self.assertEqual('good', restarted['severity'])
        self.assertEqual('当前运行平稳（历史窗口 2 次）', restarted['status_label'])

    def test_health_distinguishes_resolved_backlog_pending_items_and_last_run_error(self):
        report = self.run_scan(experience_status={'enabled': True, 'available': True, 'pending_chat': 5})
        h9 = self.check(report, 'H-9')
        self.assertEqual(h9['severity'], 'good')
        self.assertIn('待 Dream 补查聊天 5 条', h9['impact'])
        warn_report = self.run_scan(
            experience_status={'enabled': True, 'available': False, 'pending_chat': 5},
        )
        self.assertEqual(self.check(warn_report, 'H-9')['severity'], 'warn')

    def test_maintenance_callback_runs_even_when_periodic_scan_is_skipped(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        hub = SimpleNamespace(stopped=False)
        tick = Mock(return_value=(0.0, False))

        def after_tick(observed):
            self.assertIs(hub, observed)
            hub.stopped = True

        with patch.object(brain_health, '_run_health_scheduler_tick', tick), \
                patch.object(brain_health.time, 'sleep'), \
                patch.object(brain_health.threading, 'Thread',
                             side_effect=lambda *, target, **_kwargs: SimpleNamespace(start=target)):
            brain_health.start_health_scheduler(hub, after_tick=after_tick)
        tick.assert_called_once_with(hub, 0.0)
        self.assertTrue(hub.stopped)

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
