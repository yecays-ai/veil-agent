"""P7-S4 tests: Brain P7 console, append-only feedback removal, recall diagnostics and H-8 probes."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch, patch

from veil.brain import p7_console
from veil.brain.cognitive_consolidation import CognitiveConsolidator
from veil.brain.experience_provider import DEFAULTS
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


class _FakeProvider:
    def __init__(self, store, role='peter'):
        self.store = store
        self.role = role
        self.values = dict(DEFAULTS)
        self.revision = 1

    def settings(self):
        return dict(self.values)

    def settings_revision(self):
        return self.revision

    def settings_path(self):
        return f'{self.role}/experience-injection.json'

    def update_settings(self, values, *, expected_revision=None):
        if expected_revision is not None and expected_revision != self.revision:
            return {'ok': False, 'status_code': 409, 'settings_revision': self.revision,
                    'error': '配置已在其他窗口被更新，请刷新后再保存。'}
        for key, value in (values or {}).items():
            if key not in DEFAULTS:
                return {'ok': False, 'status_code': 400, 'error': f'unknown setting {key}'}
            self.values[key] = value
        self.revision += 1
        return {'ok': True, 'settings': self.settings(), 'settings_revision': self.revision}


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
        self.provider = _FakeProvider(self.store)
        self.ledger = self.cons.feedback_ledger
        self.hub = SimpleNamespace(
            data_root=self.root,
            chat=SimpleNamespace(cfg=self.cfg, store=self.store, consolidation=self.cons,
                                 experience_hint_provider=self.provider,
                                 experience_feedback=self.ledger),
        )

    def tearDown(self):
        self.temp.cleanup()

    def _seed(self, candidates):
        state = self.cons._load_state()
        state['experience_candidates'] = list(candidates)
        self.cons._save_state(state)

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

    @patch('veil.brain.experience_provider.P7_PAUSED', False)
    def test_sync_failure_is_reported_and_recoverable(self):
        self._seed([self._candidate('exp-sync')])
        for index in (1, 2):
            self.ledger.confirm_delivery(
                request_id=f'req-sync-{index}', injected=[{'id': 'exp-sync'}],
                tool_summaries=[{'tool': 'read_text_file', 'state': '成功',
                                 'call_id': f'sync-{index}', 'experience_ids': ['exp-sync']}],
            )
        view = p7_console.feedback_view(self.hub, exp_id='exp-sync')
        event_id = next(item['event_id'] for item in view['items']
                        if item['event_type'] == 'tool_outcome' and not item['removed'])
        with patch.object(self.cons, 'sync_feedback_stats', side_effect=RuntimeError('state broken')):
            res = p7_console.remove_feedback(self.hub, [event_id], action='remove')
        self.assertFalse(res['ok'])
        self.assertEqual(res['status_code'], 503)
        self.assertTrue(res['tombstone_written'])
        self.assertTrue(res['retryable'])
        pending_file = self.root / 'peter' / 'experience-feedback-sync-pending.json'
        self.assertTrue(pending_file.is_file())
        recovered = p7_console.recover_feedback_state(self.hub)
        self.assertTrue(recovered['ok'])
        self.assertTrue(recovered['recovered'])
        self.assertFalse(pending_file.exists())

    def test_paused_feedback_deletion_does_not_settle_other_history(self):
        self._seed([self._candidate('exp-paused')])
        for n in (1, 2, 3):
            self.ledger.confirm_delivery(
                request_id=f'paused-{n}', injected=[{'id': 'exp-paused'}],
                tool_summaries=[{'tool': 'read_text_file', 'state': '成功',
                                 'call_id': f'paused-call-{n}', 'experience_ids': ['exp-paused']}],
            )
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
        self.ledger.confirm_delivery(
            request_id='req-purge', injected=[{'id': 'exp-purge'}],
            tool_summaries=[{'tool': 'read_text_file', 'state': '成功',
                             'call_id': 'purge-1', 'experience_ids': ['exp-purge']}],
        )
        view = p7_console.feedback_view(self.hub, exp_id='exp-purge')
        event_id = next(item['event_id'] for item in view['items'] if item['event_type'] == 'tool_outcome')
        bundle = self.root / 'bundle-before-purge'
        brain_backup.backup_bundle(self.root / 'peter', bundle)
        res = p7_console.remove_feedback(self.hub, [event_id], action='purge', note='永久删除')
        self.assertTrue(res['ok'], res)
        self.assertTrue(res['permanent'])
        self.assertNotIn(event_id, {row.get('event_id') for row in self.ledger.read_all()})
        self.assertNotIn(f'"event_id":"{event_id}"', (self.root / 'peter' / 'experience-feedback.jsonl').read_text(encoding='utf-8'))
        brain_backup.restore_bundle(bundle, self.root / 'peter')
        restored_ids = {row.get('event_id') for row in self.ledger.read_all()}
        self.assertNotIn(event_id, restored_ids, 'old backup must not resurrect a purged row')
        self.assertNotIn(f'"event_id":"{event_id}"', (self.root / 'peter' / 'experience-feedback.jsonl').read_text(encoding='utf-8'))

    def test_settings_status_revision_and_409(self):
        first = p7_console.experience_injection_status(self.hub)
        self.assertTrue(first['available'])
        self.assertEqual(first['effective']['code'], 'disabled')
        stale = p7_console.set_experience_injection_settings(
            self.hub, {'enabled': True}, expected_revision=99)
        self.assertEqual(stale['status_code'], 409)
        ok = p7_console.set_experience_injection_settings(
            self.hub, {'enabled': True}, expected_revision=1)
        self.assertTrue(ok['ok'])
        self.assertEqual(ok['settings_revision'], 2)
        status = p7_console.experience_injection_status(self.hub)
        self.assertEqual(status['effective']['code'], 'enabled_no_candidates')
        self.assertTrue(status['settings']['enabled'])

    @patch('veil.brain.experience_provider.P7_PAUSED', False)
    def test_feedback_removal_demotes_objective_and_stays_dead_after_backup_restore(self):
        self._seed([self._candidate('exp-1')])
        for index in (1, 2):
            self.ledger.confirm_delivery(
                request_id=f'req-{index}', injected=[{'id': 'exp-1'}],
                tool_summaries=[{'tool': 'read_text_file', 'state': '成功',
                                 'call_id': f'c{index}', 'experience_ids': ['exp-1']}],
            )
        self.cons.sync_feedback_stats(reconcile=False)
        view = p7_console.feedback_view(self.hub, exp_id='exp-1')
        self.assertGreaterEqual(view['counts']['active'], 4)
        ids = [item['event_id'] for item in view['items']
               if item['event_type'] == 'tool_outcome' and not item['removed']]
        self.assertEqual(len(ids), 2)
        bundle = self.root / 'bundle'
        brain_backup.backup_bundle(self.root / 'peter', bundle)
        res = p7_console.remove_feedback(self.hub, ids, action='remove', note='Lan 删除测试')
        self.assertTrue(res['changed'])
        self.assertEqual(res['demoted'], [])
        cand = next(item for item in self.cons.list_experience_candidates() if item['id'] == 'exp-1')
        self.assertEqual(cand['status'], 'confirmed')
        self.assertFalse(cand['verification']['review_flag'])
        view = p7_console.feedback_view(self.hub, exp_id='exp-1')
        self.assertEqual(view['counts']['removed'], 2)
        self.assertTrue(all(item['removal'].get('actor') == 'lan'
                            for item in view['items'] if item['removed']))

        brain_backup.restore_bundle(bundle, self.root / 'peter')
        view = p7_console.feedback_view(self.hub, exp_id='exp-1')
        self.assertEqual(view['counts']['removed'], 2, 'backup restore must not resurrect removed feedback')

        restored = p7_console.remove_feedback(self.hub, ids[:1], action='restore')
        self.assertTrue(restored['ok'])
        view = p7_console.feedback_view(self.hub, exp_id='exp-1')
        self.assertEqual(view['counts']['removed'], 1)

    @patch('veil.brain.experience_provider.P7_PAUSED', False)
    def test_removed_delivery_updates_projection_and_startup_revalidates(self):
        self._seed([self._candidate('exp-proj', promoted_by='lan')])
        for index in (1, 2):
            self.ledger.confirm_delivery(
                request_id=f'req-proj-{index}', injected=[{'id': 'exp-proj'}],
                tool_summaries=[{'tool': 'read_text_file', 'state': '成功',
                                 'call_id': f'proj-{index}', 'experience_ids': ['exp-proj']}],
            )
        self.cons.sync_feedback_stats(reconcile=False)
        cand = next(c for c in self.cons.list_experience_candidates() if c['id'] == 'exp-proj')
        self.assertEqual(cand['verification']['exposed_count'], 2)
        view = p7_console.feedback_view(self.hub, exp_id='exp-proj')
        delivery = next(item['event_id'] for item in view['items']
                        if item['event_type'] == 'delivery_sent' and not item['removed'])
        p7_console.remove_feedback(self.hub, [delivery], action='remove')
        cand = next(c for c in self.cons.list_experience_candidates() if c['id'] == 'exp-proj')
        self.assertEqual(cand['verification']['exposed_count'], 1,
                         'removal must persist a freshly recomputed projection even without new events')

        view = p7_console.feedback_view(self.hub, exp_id='exp-proj')
        tool_ids = [item['event_id'] for item in view['items']
                    if item['event_type'] == 'tool_outcome' and not item['removed']]
        p7_console.remove_feedback(self.hub, tool_ids, action='remove')
        state = self.cons._load_state()
        state['experience_candidates'][0]['status'] = 'confirmed'
        state['experience_candidates'][0]['promoted_by'] = 'objective_corroboration'
        self.cons._save_state(state)
        sync = self.cons.sync_feedback_stats(reconcile=False, force_save=True)
        self.assertNotIn('exp-proj', sync['demoted'])
        cand = next(c for c in self.cons.list_experience_candidates() if c['id'] == 'exp-proj')
        self.assertEqual(cand['status'], 'confirmed')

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
        self.ledger.confirm_delivery(
            request_id='req-p7', injected=[{'id': 'exp-v2'}],
            tool_summaries=[{'tool': 'read_text_file', 'state': '成功',
                             'call_id': 'p7c', 'experience_ids': ['exp-v2']}],
        )
        self.ledger.confirm_delivery(
            request_id='req-other', injected=[{'id': 'exp-v2'}],
            tool_summaries=[{'tool': 'search_files', 'state': '出错',
                             'call_id': 'other-bad', 'experience_ids': ['exp-v2']}],
        )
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
