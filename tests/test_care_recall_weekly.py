import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from veil.autonomy.autonomy import AutonomyController
from veil.core.veil_agent import Store
from veil.life.life_records import LifeRecords
from veil.life.life_state import due_life_clues, state_brief


class CareRecallAndWeeklyTests(unittest.TestCase):
    def test_b1_recall_query_keeps_last_user_wake_reason_and_life_clues(self):
        ctrl = AutonomyController.__new__(AutonomyController)
        ctrl.rows = [{'current_focus': 'refactor css', 'next_step': 'check tests'}]
        ctrl._task_is_stale = lambda task, stamp: False
        life_rows = [
            {'id': 'w1', 'kind': 'note', 'title': '📦 打包快递', 'date': '2026-12-25', 'repeat': 'weekly', 'state': 'active'},
            {'id': 'w2', 'kind': 'note', 'title': '🚚 快递发货', 'date': '2026-12-26', 'repeat': 'weekly', 'state': 'active'},
        ]
        ctrl.chat = SimpleNamespace(
            history_events=[
                {'role': 'user', 'content': '我昨晚胃有点不舒服还没吃饭'},
                {'role': 'assistant', 'content': 'checking vpn status 1'},
                {'role': 'assistant', 'content': 'checking vpn status 2'},
                {'role': 'assistant', 'content': 'checking vpn status 3'},
            ],
            long_tasks=SimpleNamespace(read=lambda: {'title': 'Fix CI', 'status': 'active'}),
            life_records=SimpleNamespace(read=lambda: life_rows, daily_checks=lambda: {'days': {}}, weekly_followups=lambda: {}),
        )
        q = ctrl._recall_query(wake_reason='9:00 PM bedtime check')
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

    def test_d1_weekly_followup_statuses_control_state_brief_and_clues(self):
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
                                followups=records.weekly_followups())
            self.assertIn('🚚 快递发货 [today] [reminded once]', brief)

            # 2. snoozed via real tool invoke -> hidden from due_life_clues before 15:00, re-activates after 15:00
            res = records.invoke({'action': 'followup', 'id': pack['id'], 'date': '2026-12-25',
                                  'followup_status': 'snoozed', 'snoozed_until': '2026-12-26T15:00:00+08:00'})
            self.assertEqual(res[1], '成功', res)
            fmap = records.weekly_followups()
            brief_before = state_brief(life_rows=rows, today='2026-12-26', reference='2026-12-26T11:00:00+08:00', followups=fmap)
            self.assertIn('[snoozed until 2026-12-26T15:00:00+08:00]', brief_before)
            clues_before = due_life_clues(rows, '2026-12-26', followups=fmap, reference='2026-12-26T11:00:00+08:00')
            self.assertFalse(any('打包快递' in c for c in clues_before))
            clues_after = due_life_clues(rows, '2026-12-26', followups=fmap, reference='2026-12-26T15:30:00+08:00')
            self.assertTrue(any('打包快递' in c for c in clues_after))

            # 3. cancelled for this week via real tool invoke -> disappears; then restored via active -> reappears
            res = records.invoke({'action': 'followup', 'id': ship['id'], 'date': '2026-12-26', 'followup_status': 'cancelled'})
            self.assertEqual(res[1], '成功', res)
            brief_cancelled = state_brief(life_rows=rows, today='2026-12-26', reference='2026-12-26T16:00:00+08:00',
                                          followups=records.weekly_followups())
            self.assertNotIn('快递发货', brief_cancelled)
            res = records.invoke({'action': 'followup', 'id': ship['id'], 'date': '2026-12-26', 'followup_status': 'active'})
            self.assertEqual(res[1], '成功', res)
            brief_restored = state_brief(life_rows=rows, today='2026-12-26', reference='2026-12-26T16:05:00+08:00',
                                         followups=records.weekly_followups())
            self.assertIn('🚚 快递发货 [today]', brief_restored)

            # 4. completed via real tool invoke -> clears completely
            res = records.invoke({'action': 'followup', 'id': pack['id'], 'date': '2026-12-25', 'followup_status': 'completed'})
            self.assertEqual(res[1], '成功', res)
            res = records.invoke({'action': 'followup', 'id': ship['id'], 'date': '2026-12-26', 'followup_status': 'completed'})
            self.assertEqual(res[1], '成功', res)
            fmap_done = records.weekly_followups()
            brief_done = state_brief(life_rows=rows, today='2026-12-26', reference='2026-12-26T16:10:00+08:00', followups=fmap_done)
            self.assertNotIn('打包快递', brief_done)
            self.assertNotIn('快递发货', brief_done)
            self.assertEqual(due_life_clues(rows, '2026-12-26', followups=fmap_done, reference='2026-12-26T16:10:00+08:00'), [])


if __name__ == '__main__':
    unittest.main()
