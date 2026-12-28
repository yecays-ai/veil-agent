import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from veil.autonomy.autonomy import AutonomyController
from veil.core.veil_agent import Store
from veil.life.life_records import LifeRecords
from veil.life.life_state import due_life_clues, state_brief


class CareRecallAndWeeklyTests(unittest.TestCase):
    @patch('veil.autonomy.autonomy.datetime', wraps=datetime)
    def test_b1_recall_query_keeps_last_user_wake_reason_and_life_clues(self, clock):
        clock.now.return_value = datetime.fromisoformat("2026-12-26T10:00:00+08:00")
        ctrl = AutonomyController.__new__(AutonomyController)
        ctrl.rows = [{'current_focus': 'refactor css', 'next_step': 'check tests'}]
        ctrl._task_is_stale = lambda task, stamp: False
        life_rows = [
            {'id': 'w1', 'kind': 'note', 'title': '📦 打包快递', 'date': '2026-12-25', 'repeat': 'weekly', 'state': 'active'},
            {'id': 'w2', 'kind': 'note', 'title': '🚚 快递发货', 'date': '2026-12-26', 'repeat': 'weekly', 'state': 'active'},
        ]
        ctrl.chat = SimpleNamespace(
            model_history_events=[
                {'role': 'user', 'content': '我昨晚胃有点不舒服还没吃饭'},
                {'role': 'assistant', 'content': 'checking vpn status 1'},
                {'role': 'assistant', 'content': 'checking vpn status 2'},
                {'role': 'assistant', 'content': 'checking vpn status 3'},
            ],
            long_tasks=SimpleNamespace(read=lambda: {'title': 'Fix CI', 'status': 'active'}),
            life_records=SimpleNamespace(read=Mock(return_value=life_rows), daily_checks=Mock(return_value={'days': {}})),
        )
        q = ctrl._recall_query(wake_reason='9:00 PM bedtime check')
        ctrl.chat.life_records.read.assert_called_once_with()
        ctrl.chat.life_records.daily_checks.assert_called_once_with(life_rows)
        self.assertIn('Last user message: 我昨晚胃有点不舒服还没吃饭', q)
        self.assertIn('Wake reason: 9:00 PM bedtime check', q)
        self.assertIn('Due life items:', q)
        self.assertIn('快递发货', q)

    def test_d1_weekly_carryover_shows_on_saturday_and_clears_when_completed(self):
        rows = [
            {'id': 'pack', 'kind': 'note', 'title': '📦 打包快递', 'date': '2026-12-25', 'repeat': 'weekly', 'state': 'active'},
            {'id': 'ship', 'kind': 'note', 'title': '🚚 快递发货', 'date': '2026-12-26', 'repeat': 'weekly', 'state': 'active'},
            {'id': 'check', 'kind': 'note', 'title': '🩺 每周体检', 'date': '2026-12-25', 'repeat': 'weekly',
             'state': 'completed', 'completed_at': '2026-12-25T16:00:00+08:00'},
        ]
        brief = state_brief(life_rows=rows, today='2026-12-26', reference='2026-12-26T09:00:00+08:00')
        self.assertIn('🚚 快递发货 [today]', brief)
        self.assertIn('📦 打包快递 [unconfirmed from yesterday 2026-12-25]', brief)
        self.assertNotIn('每周体检', brief)

        clues = due_life_clues(rows, '2026-12-26')
        self.assertTrue(any('打包快递 (unconfirmed from yesterday)' in c for c in clues))
        self.assertTrue(any('快递发货 (today)' in c for c in clues))
        self.assertFalse(any('每周体检' in c for c in clues))

    @patch('veil.life.life_records.now', return_value='2026-12-26T10:00:00+08:00')
    def test_d1_weekly_followup_statuses_control_state_brief_and_clues(self, clock):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            records = LifeRecords(store, 'peter')
            pack = records.write(
                {'kind': 'note', 'title': '📦 打包快递', 'date': '2026-12-25', 'repeat': 'weekly', 'state': 'active'},
                actor='character',
            )
            ship = records.write(
                {'kind': 'note', 'title': '🚚 快递发货', 'date': '2026-12-26', 'repeat': 'weekly', 'state': 'active'},
                actor='character',
            )
            rows = records.read()

            # 1. reminded via real life_record tool invoke -> visible with [reminded once]
            res = records.invoke({'action': 'followup', 'id': ship['id'], 'date': '2026-12-26', 'followup_status': 'reminded'})
            self.assertEqual(res[1], '成功', res)
            brief = state_brief(life_rows=rows, today='2026-12-26', reference='2026-12-26T10:00:00+08:00',
                                checks=records.daily_checks())
            self.assertIn('🚚 快递发货 [today] [reminded once]', brief)

            # 2. snoozed via real tool invoke -> hidden from due_life_clues before 15:00, re-activates after 15:00
            res = records.invoke({'action': 'followup', 'id': pack['id'], 'date': '2026-12-25',
                                  'followup_status': 'snoozed', 'snoozed_until': '2026-12-26T15:00:00+08:00'})
            self.assertEqual(res[1], '成功', res)
            fmap = records.daily_checks()
            brief_before = state_brief(life_rows=rows, today='2026-12-26', reference='2026-12-26T11:00:00+08:00', checks=fmap)
            self.assertIn('[snoozed until 2026-12-26T15:00:00+08:00]', brief_before)
            clues_before = due_life_clues(rows, '2026-12-26', checks=fmap, reference='2026-12-26T11:00:00+08:00')
            self.assertFalse(any('打包快递' in c for c in clues_before))
            clues_after = due_life_clues(rows, '2026-12-26', checks=fmap, reference='2026-12-26T15:30:00+08:00')
            self.assertTrue(any('打包快递' in c for c in clues_after))
            clock.return_value = '2026-12-26T15:30:00+08:00'
            listed = json.loads(records.invoke({'action': 'list', 'kind': 'note'})[0])
            occurrence = next(r for r in listed if r['id'] == pack['id'])['occurrence']
            self.assertNotIn('followup', occurrence)
            self.assertEqual(records.daily_checks()['days']['2026-12-25'][pack['id']]['followup'], 'snoozed')

            # 3. cancelled for this week via real tool invoke -> disappears; then restored via active -> reappears
            res = records.invoke({'action': 'followup', 'id': ship['id'], 'date': '2026-12-26', 'followup_status': 'cancelled'})
            self.assertEqual(res[1], '成功', res)
            brief_cancelled = state_brief(life_rows=rows, today='2026-12-26', reference='2026-12-26T16:00:00+08:00',
                                          checks=records.daily_checks())
            self.assertNotIn('快递发货', brief_cancelled)
            listed = json.loads(records.invoke({'action': 'list', 'kind': 'note'})[0])
            self.assertEqual(next(r for r in listed if r['id'] == ship['id'])['occurrence']['followup'], 'cancelled')
            res = records.invoke({'action': 'followup', 'id': ship['id'], 'date': '2026-12-26', 'followup_status': 'active'})
            self.assertEqual(res[1], '成功', res)
            brief_restored = state_brief(life_rows=rows, today='2026-12-26', reference='2026-12-26T16:05:00+08:00',
                                         checks=records.daily_checks())
            self.assertIn('🚚 快递发货 [today]', brief_restored)

            # 4. completed via real tool invoke -> clears completely
            res = records.invoke({'action': 'followup', 'id': pack['id'], 'date': '2026-12-25', 'followup_status': 'completed'})
            self.assertEqual(res[1], '成功', res)
            res = records.invoke({'action': 'followup', 'id': ship['id'], 'date': '2026-12-26', 'followup_status': 'completed'})
            self.assertEqual(res[1], '成功', res)
            rows = records.read()
            fmap_done = records.daily_checks()
            self.assertEqual(fmap_done['days']['2026-12-25'][pack['id']]['state'], 'completed')
            self.assertEqual(fmap_done['days']['2026-12-26'][ship['id']]['state'], 'completed')
            self.assertEqual(next(row for row in rows if row['id'] == ship['id'])['state'], 'completed')
            self.assertFalse(records.path.with_name('weekly-followups.jsonl').exists())
            brief_done = state_brief(life_rows=rows, today='2026-12-26', reference='2026-12-26T16:10:00+08:00', checks=fmap_done)
            self.assertNotIn('打包快递', brief_done)
            self.assertNotIn('快递发货', brief_done)
            self.assertEqual(due_life_clues(rows, '2026-12-26', checks=fmap_done, reference='2026-12-26T16:10:00+08:00'), [])

    @patch('veil.life.life_records.now', return_value='2026-12-26T10:00:00+08:00')
    def test_followup_occurrence_validation_and_user_undo(self, clock):
        with tempfile.TemporaryDirectory() as tmp:
            records = LifeRecords(Store(Path(tmp)), 'fixture')
            pack = records.write({'kind': 'note', 'title': 'Pack', 'date': '2026-12-25', 'repeat': 'weekly'}, 'user')
            ship = records.write({'kind': 'note', 'title': 'Ship', 'date': '2026-12-26', 'repeat': 'weekly'}, 'user')
            args = {'action': 'followup', 'id': ship['id'], 'followup_status': 'snoozed'}
            for invalid in ({'date': '2026-99-99'}, {'date': '2027-01-02'}, {'snoozed_until': 'invalid'}, {'snoozed_until': '2026-12-26T12:00:00'}):
                self.assertEqual(records.invoke({**args, **invalid})[1], '被拒绝')
            records.write({'id': pack['id'], 'state': 'completed'}, 'user')
            self.assertEqual(records.daily_checks()['days']['2026-12-25'][pack['id']]['state'], 'completed')
            records.write({'id': pack['id'], 'state': 'active'}, 'user')
            self.assertEqual(records.daily_checks()['days']['2026-12-25'][pack['id']]['state'], 'unchecked')
            records.invoke({**args, 'followup_status': 'completed'})
            records.write({'id': ship['id'], 'state': 'active'}, 'user')
            self.assertIn('Ship [today]', state_brief(life_rows=records.read(), today='2026-12-26', checks=records.daily_checks()))
            clock.return_value = '2027-01-02T10:00:00+08:00'
            self.assertIn('Ship [today]', state_brief(life_rows=records.read(), today='2027-01-02', checks=records.daily_checks()))

    @patch('veil.life.life_records.now', return_value='2026-12-25T10:00:00+08:00')
    def test_cross_day_notice_and_legacy_undo(self, clock):
        with tempfile.TemporaryDirectory() as tmp:
            records = LifeRecords(Store(Path(tmp)), 'fixture')
            row = records.write({'kind': 'note', 'title': 'Pack', 'date': '2026-12-25', 'repeat': 'weekly'}, 'user')
            records.write({'id': row['id'], 'state': 'completed'}, 'user')
            records.write({'id': row['id'], 'title': 'Pack updated'}, 'user')
            # Before the check log existed, history provided the completion evidence.
            records.checks_path.unlink()
            clock.return_value = '2026-12-26T10:00:00+08:00'
            records.on_lan_record_changed = Mock()
            args = {'id': row['id'], 'occurrence_day': '2026-12-25'}
            with self.assertRaisesRegex(ValueError, 'no longer editable'):
                records.write({**args, 'occurrence_day': '2026-12-26', 'state': 'active'}, 'user')
            before = records.write({**args, 'state': 'completed'}, 'character')
            self.assertEqual(before['completed_at'], '2026-12-25T10:00:00+08:00')
            records.on_lan_record_changed.assert_not_called()
            records.write({**args, 'state': 'active'}, 'character')
            previous, after = records.on_lan_record_changed.call_args.args
            self.assertEqual((previous['state'], after['state'], after['date']), ('completed', 'active', '2026-12-25'))
            self.assertEqual(records.daily_checks()['days']['2026-12-25'][row['id']]['state'], 'unchecked')
            self.assertIn('Pack updated', state_brief(life_rows=records.read(), today='2026-12-26', checks=records.daily_checks()))
            records.write({**args, 'state': 'completed'}, 'user')
            brief = state_brief(life_rows=records.read(), today='2026-12-26',
                                reference=clock.return_value, checks=records.daily_checks())
            self.assertIn('checked today by', brief)
            self.assertIn('Pack updated', brief)
            self.assertNotIn('unconfirmed from yesterday', brief)
            self.assertEqual(records.read()[0]['date'], '2026-12-25')

    @patch('veil.life.life_records.now', return_value='2026-12-25T10:00:00+08:00')
    def test_same_day_legacy_undo_is_not_reconstructed_as_done(self, clock):
        with tempfile.TemporaryDirectory() as tmp:
            records = LifeRecords(Store(Path(tmp)), 'fixture')
            row = records.write({'kind': 'note', 'title': 'Pack', 'repeat': 'weekly', 'date': '2026-12-25',
                                 'state': 'completed'}, 'user')
            records.checks_path.unlink()
            records.write({'id': row['id'], 'state': 'active', 'occurrence_day': '2026-12-25'}, 'user')
            checks = records.daily_checks()
            self.assertEqual(checks['days']['2026-12-25'][row['id']]['state'], 'unchecked')
            self.assertIn('Pack [today]', state_brief(life_rows=records.read(), today='2026-12-25', checks=checks))


if __name__ == '__main__':
    unittest.main()
