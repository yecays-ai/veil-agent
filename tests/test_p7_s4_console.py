"""P7-S4 tests: Brain P7 console, append-only feedback removal, recall diagnostics and H-8 probes."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.brain import p7_console
from veil.brain.cognitive_consolidation import CognitiveConsolidator
from veil.brain.storage import brain_backup, brain_events, brain_writer, veil_brain
from veil.core.veil_agent import Store


class _FakeBudget:
    def reserve(self, *_args, **_kwargs):
        return 'req-cons-1', 0.001

    def mark_dispatched(self, *_args, **_kwargs):
        return True

    def release_not_sent(self, *_args, **_kwargs):
        return True

    def settle(self, *_args, **_kwargs):
        return True


def _init_db(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(veil_brain.SCHEMA)
    brain_events.ensure_schema(conn)
    brain_writer.ensure_schema(conn)
    conn.commit()
    brain_writer.refresh_digest(conn)
    conn.close()


class P7S4ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.store = Store(self.root)
        self.cfg = SimpleNamespace(id='peter', memory={'model': 'fake-embed', 'input_cny_per_million': 0})
        _init_db(self.root / 'peter' / 'brain.db')
        self.cons = CognitiveConsolidator(self.cfg, self.store, _FakeBudget(), Mock())
        self.ledger = self.cons.feedback_ledger
        self.hub = SimpleNamespace(
            data_root=self.root,
            chat=SimpleNamespace(cfg=self.cfg, store=self.store, consolidation=self.cons,
                                 experience_feedback=self.ledger),
        )

    def tearDown(self):
        self.temp.cleanup()

    def _seed(self, candidates):
        state = self.cons._load_state()
        state['experience_candidates'] = list(candidates)
        self.cons._save_state(state)

    def _seed_historical_delivery(self, request_id, exp_id, tool, state, call_id):
        feedback = {
            'schema_version': 'p7.feedback.v1', 'role': self.cfg.id,
            'at': '2026-11-28T11:00:00+08:00', 'request_id': request_id, 'exp_id': exp_id,
        }
        path = f'{self.cfg.id}/experience-feedback.jsonl'
        self.store.append(path, {**feedback, 'event_id': f'delivery-{call_id}',
                                 'event_type': 'delivery_sent', 'result_id': 'delivery'})
        self.store.append(path, {
            **feedback, 'event_id': f'outcome-{call_id}', 'event_type': 'tool_outcome',
            'result_id': f'tool:{call_id}', 'evidence_ref': f'tool:{call_id}',
            'evidence_tier': 'L2_objective_action', 'tool': tool, 'state': state,
            'outcome': 'positive' if state == '成功' else 'negative', 'run_key': request_id,
        })

    @staticmethod
    def _candidate(exp_id, *, status='confirmed', promoted_by='objective_corroboration',
                   supersedes='', superseded_by='', guidance='check the file first', created='2026-11-28T10:00:00+08:00'):
        return {
            'id': exp_id, 'schema_version': 'p7.experience.v1', 'content_key': exp_id,
            'kind': 'tool_lesson', 'experience_type': 'success', 'domain': 'work_method',
            'trigger_condition': 'when a file read fails', 'guidance': guidance,
            'reason': 'test', 'evidence_refs': ['tool:c1'], 'status': status,
            'promoted_by': promoted_by, 'created_at': created, 'updated_at': created,
            'supersedes': supersedes, 'superseded_by': superseded_by,
            'verification': {'exposed_count': 2, 'positive_outcomes': 2, 'negative_outcomes': 0,
                             'consecutive_negatives': 0, 'review_flag': False},
        }

    def test_full_candidate_query_pages_old_history(self):
        candidates = [self._candidate(f'exp-old-{index}', status='confirmed',
                                      created=f'2026-11-{1 + index % 27:02d}T10:00:00+08:00')
                      for index in range(205)]
        self._seed(candidates)
        self.assertEqual(len(self.cons.all_experience_candidates()), 205)
        first = self.cons.experience_candidates_page(page=1, limit=100)
        last = self.cons.experience_candidates_page(page=3, limit=100)
        self.assertEqual(first['total'], 205)
        self.assertEqual(last['pages'], 3)
        self.assertEqual(len(last['items']), 5)
        oldest_id = last['items'][-1]['id']
        detail = p7_console.experience_detail(self.hub, oldest_id)
        self.assertTrue(detail['ok'], detail)
        status = self.cons.status(experience_page=3, experience_limit=100)
        self.assertEqual(status['experience_paging']['total'], 205)
        self.assertEqual(len(status['experience_candidates']), 5)

    def test_paused_feedback_deletion_does_not_settle_other_history(self):
        self._seed([self._candidate('exp-paused')])
        for n in (1, 2, 3):
            self._seed_historical_delivery(f'paused-{n}', 'exp-paused', 'read_text_file', '成功', f'paused-call-{n}')
        first, second, untouched = [row['event_id'] for row in self.ledger.read_active_rows()
                                    if row['event_type'] == 'tool_outcome']
        before = self.cons._load_state()
        removed = p7_console.remove_feedback(self.hub, [first], action='remove')
        self.assertTrue(removed['ok'], removed)
        self.assertNotIn(first, {row['event_id'] for row in self.ledger.read_active_rows()})
        purged = p7_console.remove_feedback(self.hub, [second], action='purge')
        self.assertTrue(purged['ok'], purged)
        self.assertNotIn(second, {row['event_id'] for row in self.ledger.read_all()})
        self.assertIn(untouched, {row['event_id'] for row in self.ledger.read_active_rows()})
        after = self.cons._load_state()
        self.assertEqual(after['processed_feedback_ids'], before['processed_feedback_ids'])
        current, original = after['experience_candidates'][0], before['experience_candidates'][0]
        self.assertEqual(current['status'], original['status'])
        for key in ('exposed_count', 'positive_outcomes', 'negative_outcomes', 'review_flag'):
            self.assertEqual(current['verification'][key], original['verification'][key])

    def test_permanent_purge_removes_content_and_backup_cannot_resurrect(self):
        self._seed([self._candidate('exp-purge')])
        self._seed_historical_delivery('req-purge', 'exp-purge', 'read_text_file', '成功', 'purge-1')
        view = p7_console.feedback_view(self.hub, exp_id='exp-purge')
        event_id = next(item['event_id'] for item in view['items'] if item['event_type'] == 'tool_outcome')
        bundle = self.root / 'bundle-before-purge'
        with patch.object(brain_backup, 'COMPANION_FILES',
                          tuple(name for name in brain_backup.COMPANION_FILES if name != 'cognitive-consolidation-state.json')):
            brain_backup.backup_bundle(self.root / 'peter', bundle)
        self.cons._save_state({**self.cons._load_state(), 'processed_feedback_ids': {event_id: True}})
        stale_state = self.cons._load_state()
        res = p7_console.remove_feedback(self.hub, [event_id], action='purge', note='永久删除')
        self.assertTrue(res['ok'], res)
        self.assertTrue(res['permanent'])
        self.assertNotIn(event_id, {row.get('event_id') for row in self.ledger.read_all()})
        self.assertNotIn(f'"event_id":"{event_id}"', (self.root / 'peter' / 'experience-feedback.jsonl').read_text(encoding='utf-8'))
        receipt = next(row for row in p7_console.feedback_view(self.hub)['items'] if row['purged_event_id'])
        self.assertEqual(receipt['purged_event_id'], event_id)
        self.assertFalse(p7_console.remove_feedback(self.hub, [receipt['event_id']], action='purge')['ok'])
        self.assertEqual(self.ledger.remove_events([receipt['event_id']], action='restore'), [])
        self.cons._save_state(stale_state)
        self.assertNotIn(event_id, self.cons._load_state()['processed_feedback_ids'])
        self.store.replace(self.cons.state_path(), stale_state)
        brain_backup.restore_bundle(bundle, self.root / 'peter')
        self.assertNotIn(event_id, self.cons._load_state()['processed_feedback_ids'])
        self.assertEqual(p7_console.remove_feedback(self.hub, [event_id], action='purge')['changed'], 0)
        restored_ids = {row.get('event_id') for row in self.ledger.read_all()}
        self.assertNotIn(event_id, restored_ids, 'old backup must not resurrect a purged row')
        self.assertNotIn(f'"event_id":"{event_id}"', (self.root / 'peter' / 'experience-feedback.jsonl').read_text(encoding='utf-8'))

    def test_background_recovers_only_committed_feedback_without_reading_page(self):
        from veil.server.settings_notices import publish_maintenance
        from veil.tools.user_notices import UserNotices

        self._seed_historical_delivery('req-purge', 'exp-purge', 'read_text_file', '成功', 'pending')
        event_id = 'outcome-pending'
        state = self.cons._load_state()
        state['processed_feedback_ids'] = {event_id: True, 'untouched': True}
        self.cons._save_state(state)
        with patch.object(self.store, 'replace', side_effect=OSError('synthetic disk failure')):
            status = p7_console.purge_feedback(self.hub, [event_id])
        self.assertFalse(status['ok'])
        self.assertTrue(status['tombstone_written'])
        pending = p7_console._sync_pending_file(self.hub)
        payload = json.loads(pending.read_text(encoding='utf-8'))
        payload['event_ids'].append('untouched')
        payload['next_at'] = '2000-01-01T00:00:00+00:00'
        pending.write_text(json.dumps(payload), encoding='utf-8')
        self.hub.chat.user_notices = UserNotices(self.store.root, 'peter')
        self.hub.chat.budget = SimpleNamespace(store=self.store)
        self.hub.push = Mock()
        with (
            patch.object(self.ledger, 'purge_events', side_effect=AssertionError('background cannot re-delete')),
            patch.object(p7_console, 'feedback_view', side_effect=AssertionError('page was opened')),
        ):
            publish_maintenance(self.hub)
            publish_maintenance(self.hub)
        self.assertEqual(json.loads(pending.read_text(encoding='utf-8'))['event_ids'], ['untouched'])
        self.assertTrue(p7_console.feedback_view(self.hub)['sync_pending'])
        self.hub.push.assert_not_called()
        notices = self.hub.chat.user_notices.maintenance_items()
        self.assertEqual(sum('未写入删除记录' in row['text'] for row in notices), 1)
        self.assertEqual(self.cons._load_state()['processed_feedback_ids'], {'untouched': True})
        self.assertEqual(sum(r['event_type'] == 'feedback_purged' for r in self.ledger.read_all()), 1)

    def test_experience_detail_history_diff_trial_and_recall_diagnostics(self):
        self._seed([
            self._candidate('exp-v1', status='outdated', superseded_by='exp-v2',
                            guidance='read the file', created='2026-11-28T09:00:00+08:00'),
            self._candidate('exp-v2', status='confirmed', supersedes='exp-v1',
                            guidance='read the file then retry once', created='2026-11-28T10:00:00+08:00'),
        ])
        detail = p7_console.experience_detail(self.hub, 'exp-v2')
        self.assertTrue(detail['ok'])
        self.assertEqual(len(detail['history']), 2)
        self.assertTrue(detail['history'][1]['diff_from_previous'])
        self.assertIn('retry once', '\n'.join(detail['history'][1]['diff_from_previous']))

        self.store.append('peter/context-log.jsonl', {
            'time': '2026-11-28T11:00:00+08:00', 'request_id': 'req-p7', 'sent': True,
            'p7_experience_hints': {
                'status': 'injected', 'selected': 1, 'used_tokens': 80, 'budget_tokens': 600,
                'provider_selected': 3, 'filter_reasons': ['filtered_cooldown'],
                'injected_items': [{'id': 'exp-v2', 'match_score': 0.83}],
                'trial': {'trial_id': 'trial-1', 'experience_id': 'exp-trial'},
            },
        })
        self._seed_historical_delivery('req-p7', 'exp-v2', 'read_text_file', '成功', 'p7c')
        self._seed_historical_delivery('req-other', 'exp-v2', 'search_files', '出错', 'other-bad')
        recall = p7_console.recall_diagnostics(self.hub, limit=5)
        self.assertTrue(recall['available'])
        item = recall['items'][0]
        self.assertEqual(item['status'], 'injected')
        self.assertEqual(item['injected_items'][0]['match_score'], 0.83)
        self.assertTrue(item['injected_items'][0]['guidance'])
        self.assertTrue(item['delivery'])
        self.assertFalse(any(d.get('event_type') == 'tool_outcome' and d.get('state') == '出错'
                             for d in item['delivery']), 'diagnostics must not attach other requests')

    def test_recall_keeps_historical_content_and_candidate_details(self):
        self._seed([self._candidate('exp-hist', status='uncertain',
                                    guidance='current guidance text')])
        self.store.append('peter/context-log.jsonl', {
            'time': '2026-11-29T05:00:00+08:00', 'request_id': 'req-hist', 'sent': True,
            'p7_experience_hints': {
                'status': 'injected', 'selected': 1, 'used_tokens': 60, 'budget_tokens': 600,
                'provider_selected': 2, 'candidate_pool': 2, 'item_limit': 2,
                'candidates': [
                    {'id': 'exp-hist', 'decision': 'selected', 'score': 0.81,
                     'channels': {'semantic': 0.7, 'signal': 0.9, 'lexical': 0.5}, 'reasons': []},
                    {'id': 'exp-drop', 'decision': 'filtered', 'score': 0.2,
                     'channels': {}, 'reasons': ['threshold']},
                ],
                'candidates_truncated': False,
                'injected_items': [{
                    'id': 'exp-hist', 'guidance': 'historical guidance text',
                    'trigger_condition': 'historical trigger', 'status': 'confirmed',
                    'tier': 'L1_user_feedback', 'match_score': 0.81,
                    'content_source': 'injected',
                }],
            },
        })
        item = p7_console.recall_diagnostics(self.hub, limit=5)['items'][0]
        injected = item['injected_items'][0]
        self.assertEqual(injected['guidance'], 'historical guidance text')
        self.assertEqual(injected['trigger_condition'], 'historical trigger')
        self.assertEqual(injected['status'], 'confirmed')
        self.assertEqual(injected['current']['guidance'], 'current guidance text')
        self.assertEqual(injected['current']['status'], 'uncertain')
        self.assertEqual(item['candidate_pool'], 2)
        self.assertEqual(len(item['candidates']), 2)
        self.assertEqual(item['candidates'][1]['reasons'], ['threshold'])
        self.assertEqual(item['item_limit'], 2)

    def test_health_checks_report_each_injected_fault(self):
        role = self.root / 'peter'
        state = {
            'experience_candidates': [
                {**self._candidate('exp-veto'), 'guidance': 'forbidden lesson'},
                {**self._candidate('exp-review'),
                 'verification': {'review_flag': True, 'consecutive_negatives': 2}},
            ],
            'vetoed_experiences': ['forbidden lesson'],
        }
        (role / 'cognitive-consolidation-state.json').write_text(
            json.dumps(state, ensure_ascii=False), encoding='utf-8')
        (role / 'experience-injection.json').write_text(
            json.dumps({'enabled': True}), encoding='utf-8')
        rows = [
            {'event_id': 'dup', 'idem_key': 'a', 'event_type': 'tool_outcome',
             'role': 'ghost', 'request_id': 'r1', 'exp_id': 'exp-veto', 'outcome': 'positive'},
            {'event_id': 'dup', 'idem_key': 'a', 'event_type': 'tool_outcome',
             'role': 'peter', 'request_id': 'r1', 'exp_id': 'exp-veto', 'outcome': 'positive'},
            {'event_id': 'pending-1', 'idem_key': 'b', 'event_type': 'pending_delivery',
             'role': 'peter', 'request_id': 'r2', 'exp_id': 'exp-veto',
             'at': '2026-11-27T10:00:00+08:00'},
        ]
        (role / 'experience-feedback.jsonl').write_text(
            '\n'.join(json.dumps(row) for row in rows) + '\n', encoding='utf-8')
        context = [{'sent': True, 'request_id': f'r{i}', 'time': '2026-11-29T01:00:00+08:00',
                    'p7_experience_hints': {'status': 'injected',
                                            'injected_items': [{'id': 'exp-veto'},
                                                               {'id': 'exp-review', 'match_score': 0.2}]}}
                   for i in range(25)]
        (role / 'context-log.jsonl').write_text(
            '\n'.join(json.dumps(row) for row in context) + '\n', encoding='utf-8')
        (self.root / 'costs.jsonl').write_text(
            json.dumps({'type': 'settle', 'time': datetime.now().astimezone().isoformat(),
                        'character': 'peter', 'category': 'p7_experience_gate',
                        'amount': 0.5, 'id': 'cost-p7-1'}) + '\n', encoding='utf-8')
        (role / 'experience-feedback-errors.jsonl').write_text(
            json.dumps({'action': 'finalize', 'error': 'OSError'}) + '\n', encoding='utf-8')
        health = p7_console.health_checks(role)
        self.assertEqual(health['checked'], 7)
        ids = {item['id'] for item in health['items']}
        self.assertEqual(ids, {'P7-1', 'P7-2', 'P7-3', 'P7-4', 'P7-5', 'P7-6', 'P7-9'})
        severities = {item['id']: item['severity'] for item in health['items']}
        for check_id in ('P7-1', 'P7-2', 'P7-3', 'P7-4'):
            self.assertEqual(severities[check_id], 'error', check_id)
        for check_id in ('P7-5', 'P7-6', 'P7-9'):
            self.assertIn(severities[check_id], ('warn', 'error'), check_id)
        self.assertTrue(all(item['action'] for item in health['items']
                            if item['severity'] in ('warn', 'error')))

    def test_uncertain_injection_without_flags_does_not_fail_p7_2(self):
        role = self.root / 'peter'
        state = {'experience_candidates': [{**self._candidate('exp-unc'), 'status': 'uncertain'}]}
        (role / 'cognitive-consolidation-state.json').write_text(
            json.dumps(state, ensure_ascii=False), encoding='utf-8')
        (role / 'experience-injection.json').write_text(json.dumps({'enabled': True}), encoding='utf-8')
        (role / 'context-log.jsonl').write_text(json.dumps({
            'sent': True, 'request_id': 'req-unc', 'time': '2026-12-01T20:35:00+08:00',
            'p7_experience_hints': {'status': 'injected', 'injected_items': [{'id': 'exp-unc'}]},
        }) + '\n', encoding='utf-8')
        health = p7_console.health_checks(role)
        p7_2 = next(item for item in health['items'] if item['id'] == 'P7-2')
        self.assertEqual(p7_2['severity'], 'good')


if __name__ == '__main__':
    unittest.main()
