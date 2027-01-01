"""Ticket 139: Peter's own wake rhythm, several alarms with notes, and a natural wake that varies."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.chat_fixture import write_character
from veil.autonomy.autonomy import AutonomyController
from veil.chat import tool_dispatch as chat_dispatch
from veil.chat import tool_schemas as chat_tools
from veil.core.veil_agent import ActivityState, Budget, Chat, Store
from veil.server.web_agent import Hub
from veil.tools.tool_access import tool_policy

CONFIG = '''[autonomy]
interval_minutes = 90
daily_max_runs = 12
daily_budget_cny = "3"
quiet_hours = "01:00-06:00"
quiet_hours_enabled = false
'''


class WakeControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cfg = write_character(root, config=CONFIG)
        self.store = Store(root / 'data')
        model = Mock(return_value=('Decision: rest\nReason: x\nFocus: x\nNext step: x', 100, 30, 0))
        self.chat = Chat(self.cfg, self.store, Budget(self.store, autonomy_daily=self.cfg.autonomy['daily_budget_cny']),
                         model)
        self.activity = ActivityState(self.store.root / 'test' / 'resident-state.json')
        self.activity.set(True)
        self.controller = AutonomyController(self.chat, Hub('Test', self.activity))

    def seed_alarms(self, alarms):
        self.store.replace('test/autonomy-alarm.json', {'alarms': alarms})

    def past_alarm(self, alarm_id, minutes_ago, note):
        return {'alarm_id': alarm_id, 'state': 'pending', 'reason': note,
                'at': (datetime.now().astimezone() - timedelta(minutes=minutes_ago)).isoformat()}

    def reservation_clock(self, limit=2):
        self.current = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
        self.controller.started_at = self.current - timedelta(hours=8)
        self.activity._save({**self.activity.snapshot(), 'enabled_at': self.controller.started_at.isoformat()})
        self.activity.set_budget_limits({'daily_max_runs': limit})
        patcher = patch('veil.autonomy.autonomy.datetime', wraps=datetime)
        self.addCleanup(patcher.stop)
        clock = patcher.start()
        clock.now.side_effect = lambda: self.current
        self.chat.budget.clock = lambda: self.current.isoformat()
        self.record_wake(self.current - timedelta(hours=6))

    def record_wake(self, stamp=None):
        at = (stamp or self.current).isoformat()
        self.controller._append(dict(started_at=at, finished_at=at, decision='', reason='', result_reason='',
                                     current_focus='', next_step='', tools=[], lab_files_changed=[], result='完成', cost_cny='0'))

    def schedule_alarm(self, at, note):
        args = json.dumps({'at': at.isoformat(), 'reason': note})
        call = SimpleNamespace(function=SimpleNamespace(name='set_my_alarm', arguments=args))
        return chat_dispatch._execute_tool_call(self.chat, call, 'request', 'call', False).result

    def test_near_alarm_can_use_a_full_note_and_change_rhythm_without_a_reason(self):
        self.reservation_clock()
        at = self.current + timedelta(seconds=10)
        note = '字' * 1500
        self.assertIn('is scheduled', self.schedule_alarm(at, note))
        self.assertIn('exceed', self.schedule_alarm(at, '字' * 12000))
        self.assertEqual(self.controller.adjust_my_clock(dict(mode='silent', minutes=1))[1], '成功')
        self.current = at
        self.assertTrue(self.controller.claim_due())
        self.assertEqual(self.controller.claimed_wake_reason, note)

    def test_status_does_not_retire_an_unconfirmed_alarm(self):
        self.seed_alarms([dict(self.past_alarm('one', 1, 'Note'), state='claimed')])
        with patch.object(self.chat.paused_tasks, 'save', side_effect=AssertionError):
            self.controller.status()
        self.assertEqual(self.controller._read_alarms()[0]['state'], 'claimed')

    def test_due_reuses_alarm_and_daily_count_reads(self):
        self.reservation_clock()
        self.schedule_alarm(self.current + timedelta(hours=1), 'Later')
        with patch.object(self.controller, '_read_alarms', wraps=self.controller._read_alarms) as alarms, \
                patch.object(self.controller, '_eligible_count', wraps=self.controller._eligible_count) as count:
            self.assertFalse(self.controller.due())
            alarms.assert_called_once()
            count.assert_called_once()

    def test_last_ordinary_slot_is_reserved_until_alarm_rings(self):
        self.reservation_clock()
        at = self.current + timedelta(hours=8)
        self.assertIn('1 reserved', self.schedule_alarm(at, 'Evening reminder'))
        self.assertEqual(self.controller.status()['next_wake_at'], at.isoformat())
        self.assertFalse(self.controller.claim_due())
        self.current = at
        self.assertTrue(self.controller.claim_due())
        self.assertEqual(self.controller.claimed_wake_reason, 'Evening reminder')
        with patch('veil.autonomy.autonomy.now', return_value=self.current.isoformat()):
            self.controller.run()
        self.assertEqual(self.controller.status()['wakes_today'], 2)
        self.assertEqual(self.controller._read_alarms()[-1]['state'], 'consumed')
        self.assertFalse(self.controller.claim_due())

    def test_same_time_alarms_share_slot_and_cancel_releases_reservation(self):
        self.reservation_clock(limit=3)
        first = self.current + timedelta(hours=2)
        second = self.current + timedelta(hours=4)
        self.schedule_alarm(first, 'First')
        receipt = self.schedule_alarm(first, 'Same time')
        self.assertIn('1 reserved', receipt)
        # One of two remaining slots remains available to a natural wake.
        self.assertTrue(self.controller.due())
        self.schedule_alarm(second, 'Later')
        self.assertFalse(self.controller.claim_due())
        self.assertEqual(self.controller.status()['next_wake_at'], first.isoformat())
        self.controller.set_my_alarm({'at': '', 'cancel': self.controller._pending_alarms()[-1]['alarm_id']})
        self.assertTrue(self.controller.claim_due())
        self.assertIsNone(self.controller.claimed_wake_reason)
        self.current = first
        self.assertTrue(self.controller.claim_due())
        self.assertEqual(self.controller.claimed_wake_reason, ['First', 'Same time'])

    def test_tomorrow_alarm_and_newly_enabled_quiet_alarm_do_not_reserve_today(self):
        self.reservation_clock()
        tomorrow = self.current + timedelta(days=1)
        self.schedule_alarm(tomorrow, 'Tomorrow')
        self.assertTrue(self.controller.claim_due())
        at = self.current + timedelta(hours=2)
        self.schedule_alarm(at, 'Today')
        self.controller.quiet_hours = ((13, 0), (15, 0))
        self.controller.set_quiet_enabled(True)
        self.assertTrue(self.controller.claim_due())
        self.current = at + timedelta(hours=2)
        self.assertTrue(self.controller.claim_due())
        self.assertIsNone(self.controller.claimed_wake_reason)
        self.assertEqual(next(a['missed_reason'] for a in self.controller._read_alarms() if a['reason'] == 'Today'), 'night quiet hours')

    def test_reservation_does_not_block_garden_and_lower_limit_stays_hard(self):
        self.reservation_clock()
        at = self.current + timedelta(hours=2)
        self.schedule_alarm(at, 'Today')
        with patch.object(self.controller, 'garden_wake_enabled', return_value=True):
            self.controller.queue_garden_wake('game_turn_required')
            self.assertTrue(self.controller.claim_due())
            self.assertFalse(self.controller.claimed_wake_reason['uses_ordinary_wake_slot'])
            self.controller.rows.append(dict(started_at=self.current.isoformat(), wake_source='garden'))
        self.assertEqual(self.controller.status()['next_wake_at'], at.isoformat())
        self.activity.set_budget_limits({'daily_max_runs': 1})
        self.current = at
        self.assertFalse(self.controller.claim_due())
        self.assertEqual(self.controller._read_alarms()[-1]['missed_reason'], 'daily wake limit reached')

    def test_tomorrow_alarm_visible_after_todays_limit_is_spent(self):
        self.reservation_clock(limit=1)
        at = self.current + timedelta(days=1)
        self.schedule_alarm(at, 'Tomorrow')
        self.assertEqual(self.controller.status()['next_wake_at'], at.isoformat())
        self.assertFalse(self.controller.claim_due())
        self.activity.set_budget_limits({'daily_max_runs': 2})
        self.record_wake()
        self.current = self.current.replace(hour=23)
        midnight = at.replace(hour=0)
        self.assertEqual(self.controller.status()['next_wake_at'], midnight.isoformat())
        self.current = midnight + timedelta(minutes=1)
        self.assertTrue(self.controller.claim_due())
        self.assertIsNone(self.controller.claimed_wake_reason)
        self.assertEqual(self.controller.status()['next_wake_at'], self.current.isoformat())

    def test_accepted_garden_wake_survives_model_cooldown(self):
        self.reservation_clock(limit=1)
        router = self.chat.model_router
        now = router._now()
        primary = {'id': 'primary', 'key_set': True, 'provider': self.chat.cfg.provider}
        with patch.object(self.controller, 'garden_wake_enabled', return_value=True), patch.object(
                router, '_candidates_for_role', return_value=[primary]):
            self.assertFalse(self.controller.queue_garden_wake('game_turn_required'))
            router.record_failure('primary', 'timeout', TimeoutError(), cfg=self.chat.cfg)
            self.assertFalse(self.controller.due())
            self.assertFalse(self.controller.claim_due())
            self.assertEqual(self.controller.garden_wake_pending, {'game_turn_required'})
            with patch.object(router, '_now', return_value=now + timedelta(minutes=3)):
                self.assertTrue(self.controller.claim_due())
            self.assertEqual(self.controller.claimed_wake_reason['source'], 'garden')

    def test_garden_hint_arriving_during_cooldown_waits_for_route(self):
        self.reservation_clock(limit=1)
        with patch.object(self.controller, 'garden_wake_enabled', return_value=True), patch(
                'veil.autonomy.wake_context.routes_cooling', return_value=True) as cooling:
            self.assertIs(self.controller.queue_garden_wake('game_turn_required'), False)
            self.assertFalse(self.controller.claim_due())
            self.assertEqual(self.controller.garden_wake_pending, {'game_turn_required'})
            cooling.return_value = False
            self.assertTrue(self.controller.claim_due())
            self.assertEqual(self.controller.claimed_wake_reason['source'], 'garden')
            self.assertFalse(self.controller.garden_wake_pending)

    def test_same_time_long_notes_reserve_more_than_one_batch(self):
        self.reservation_clock(limit=3)
        at = self.current + timedelta(hours=2)
        for i in range(5):
            receipt = self.schedule_alarm(at, str(i) + '字' * 299)
        self.assertIn('2 reserved', receipt)
        self.assertFalse(self.controller.due())
        self.current = at
        self.assertTrue(self.controller.claim_due())
        self.assertEqual(len(self.controller.claimed_alarm_ids), 4)
        self.assertEqual(len(self.controller._pending_alarms()), 1)

    def test_garden_does_not_move_the_natural_wake_or_consume_slots(self):
        first = self.controller.next_wake()
        for index in range(24):
            stamp = first - timedelta(minutes=24 - index)
            self.controller.rows.append(dict(started_at=stamp.isoformat(), wake_source='garden'))
        self.assertEqual(self.controller.next_wake(), first)
        self.assertEqual(self.controller._eligible_count(), 0)

    def test_due_natural_wake_runs_before_another_pending_garden_batch(self):
        self.controller.started_at -= timedelta(hours=10)
        self.activity._save({**self.activity.snapshot(), 'enabled_at': self.controller.started_at.isoformat()})
        self.assertLess(self.controller.next_wake(), datetime.now().astimezone())
        reasons = {'game_turn_required', 'forum_notification_available', 'chat_notification_available'}
        with patch.object(self.controller, 'garden_wake_enabled', return_value=True):
            for reason in reasons:
                self.controller.queue_garden_wake(reason)
            self.assertTrue(self.controller.claim_due())
            self.assertIsNone(self.controller.claimed_wake_reason)
            self.assertEqual(self.controller.garden_wake_pending, reasons)
            self.controller.run()
            self.assertEqual(self.controller._eligible_count(), 1)
            # A very short custom interval can be due again while Garden is waiting.
            with patch.object(self.controller, 'next_wake', return_value=self.controller.started_at):
                self.assertTrue(self.controller.claim_due())
            self.assertEqual(set(self.controller.claimed_wake_reason['reasons']), reasons)
            self.controller.run()
            self.assertEqual(self.controller._eligible_count(), 1)
            self.assertFalse(self.controller.garden_wake_pending)
            self.assertEqual(self.controller.rows[-1].get('wake_source'), 'garden')
            self.controller.queue_garden_wake('forum_notification_available')
            with patch.object(self.controller, 'next_wake', return_value=self.controller.started_at):
                self.assertTrue(self.controller.claim_due())
            self.assertIsNone(self.controller.claimed_wake_reason)
            self.assertEqual(self.controller.garden_wake_pending, {'forum_notification_available'})

    def test_alarm_can_ring_without_a_note(self):
        self.reservation_clock()
        at = (self.current + timedelta(hours=1)).isoformat()
        self.assertEqual(self.controller.set_my_alarm({'at': at})[1], '成功')
        self.assertEqual(self.controller.alarm_notes(self.controller._pending_alarms()), at)

    def test_long_range_alarms_can_be_found_and_cancelled_beyond_the_brief(self):
        from veil.autonomy.wake_record import read_activity
        for i in range(28):
            at = datetime.now().astimezone() + timedelta(days=i + 8)
            result, state, _ = self.controller.set_my_alarm({'at': at.isoformat(), 'reason': 'Trip ' + str(i) + 'x' * 600})
            self.assertEqual(state, '成功', result)
        self.assertIn('my_log(view=alarms)', self.controller.wake_count_text())
        args, raw = {'view': 'alarms'}, ''
        while True:
            page = json.loads(read_activity(self.chat, args)[0])
            raw += page['text']
            if page['next_offset'] is None:
                break
            args.update(offset=page['next_offset'], version=page['version'])
        alarms = list(map(json.loads, raw.splitlines()))
        self.assertEqual(len(alarms), 28)
        key = alarms[-1]['alarm_id']
        self.assertEqual(self.controller.set_my_alarm(dict(at='', reason='', cancel=key))[1], '成功')
        self.assertEqual(len(self.controller._pending_alarms()), 27)

    def test_natural_wake_varies_but_a_restart_gets_the_same_time(self):
        start = datetime(2026, 10, 27, 8, 0).astimezone()
        waits = [self.controller._natural_wait(start + timedelta(minutes=7 * i), 90) for i in range(400)]
        self.assertGreater(len(set(waits)), 20)
        self.assertTrue(70 <= sum(waits) / len(waits) <= 110)
        self.assertTrue(all(wait > 0 for wait in waits))
        self.assertLess(min(waits), 20)
        self.assertGreater(max(waits), 270)
        self.assertEqual(self.controller._natural_wait(start, 90), self.controller._natural_wait(start, 90))

    def test_custom_changes_the_pace_and_expires_back_to_normal(self):
        start = datetime(2026, 10, 27, 8, 0).astimezone()
        quieter = [self.controller._natural_wait(start + timedelta(minutes=7 * i), 225) for i in range(200)]
        self.assertGreater(sum(quieter) / len(quieter), 150)
        self.controller.chat.store.replace(self.controller.chat.cfg.id + '/autonomy-rhythm.json', {
            'mode': 'custom', 'interval_minutes': 225, 'reason': 'Read quietly', 'set_at': start.isoformat(),
            'until': (datetime.now().astimezone() + timedelta(hours=2)).isoformat()})
        self.assertIn('Read quietly', self.controller.wake_count_text())
        _, state, _ = self.controller.adjust_my_clock({'mode': 'custom', 'minutes': 60, 'reason': 'x'})
        self.assertEqual(state, '被拒绝')
        _, state, _ = self.controller.adjust_my_clock(
            {'mode': 'custom', 'minutes': 60, 'interval_minutes': 45, 'reason': 'Busy afternoon.'})
        self.assertEqual(state, '成功')
        self.assertIn('every 45 minutes', self.controller.rhythm_text())
        later = datetime.now().astimezone() + timedelta(minutes=61)
        with patch('veil.autonomy.autonomy.datetime') as clock:
            clock.now.return_value = later
            clock.fromisoformat = datetime.fromisoformat
            self.assertEqual(self.controller._read_rhythm()['mode'], 'normal')
        _, state, _ = self.controller.adjust_my_clock({'mode': 'normal'})
        self.assertEqual(state, '成功')
        self.assertTrue(self.controller.rhythm_text().startswith('normal'))
        saved = json.loads(self.controller.rhythm_path.read_text(encoding='utf-8'))
        self.assertEqual(set(saved), {'mode', 'set_at', 'time'})
        self.assertEqual(saved['mode'], 'normal')
        restored = AutonomyController(self.chat, self.controller.hub)._read_rhythm()
        self.assertEqual(restored, {'mode': 'normal', 'since': datetime.fromisoformat(saved['set_at']).astimezone()})

    def test_calendar_boundary_does_not_disable_explicit_alarms(self):
        current = datetime.now().astimezone()
        minutes = int((current.replace(year=9999, month=12, day=31, hour=23, minute=55, second=0, microsecond=0) - current).total_seconds() // 60)
        _, state, _ = self.controller.adjust_my_clock(dict(mode='custom', minutes=minutes,
                                                          interval_minutes=minutes, reason='Long break'))
        self.assertEqual(state, '成功')
        at = (current + timedelta(hours=2)).isoformat()
        self.controller.set_my_alarm(dict(at=at, reason='Check in'))
        with patch.object(self.controller, '_natural_wait', side_effect=[minutes * 2, 90]):
            self.assertEqual(self.controller.next_wake().isoformat(), at)

    def test_silent_stops_natural_wakes_but_his_alarm_still_rings(self):
        _, state, _ = self.controller.adjust_my_clock(
            {'mode': 'silent', 'minutes': 180, 'reason': 'Lan is asleep.'})
        self.assertEqual(state, '成功')
        self.controller.started_at -= timedelta(hours=10)
        self.assertIsNone(self.controller.next_wake())
        self.assertIn('Lan is asleep.', self.controller.wake_count_text())
        self.assertFalse(self.controller.due())
        self.seed_alarms(self.controller._read_alarms() + [self.past_alarm('a1', 1, 'Finish the sentence I left.')])
        self.assertTrue(self.controller.claim_due())
        self.assertEqual(self.controller.claimed_wake_reason, 'Finish the sentence I left.')

    def test_network_loss_leaves_alarm_pending_without_blocking_local_models(self):
        alarm = self.past_alarm('network', 1, 'Continue later.')
        self.seed_alarms([alarm])
        remote = {'key_set': True, 'provider': {**self.cfg.provider, 'base_url': 'https://model.example.invalid/v1'}}
        local = {'key_set': True, 'provider': {**self.cfg.provider, 'base_url': 'http://127.0.0.1:8000/v1'}}
        with patch('veil.core.model_routing._internet_connected', return_value=False) as online, patch.object(
                self.chat.model_router, '_candidates_for_role', return_value=[remote]) as routes:
            self.assertFalse(self.controller.claim_due())
            self.assertEqual(self.controller._pending_alarms(), [alarm])
            self.assertEqual(self.controller._eligible_count(), 0)
            routes.return_value = [remote, local]
            self.assertTrue(self.controller.due())
            routes.return_value = [remote]
            online.return_value = True
            self.assertTrue(self.controller.claim_due())
            self.assertEqual(self.controller.claimed_wake_reason, alarm['reason'])

    def test_route_cooldown_keeps_due_alarm_pending_without_spending_a_wake(self):
        alarm = self.past_alarm('a1', 1, 'Pick up a thread.')
        self.seed_alarms(self.controller._read_alarms() + [alarm])
        router = self.chat.model_router
        now = router._now()
        primary = {'id': 'primary', 'key_set': True, 'provider': self.chat.cfg.provider}
        with patch.object(router, '_now', return_value=now), patch.object(
                router, '_candidates_for_role', return_value=[
                    primary, {'id': 'backup', 'key_set': False}]):
            router.record_failure('primary', 'timeout', TimeoutError(), cfg=self.chat.cfg)
            self.assertFalse(self.controller.due())
            self.assertFalse(self.controller.claim_due())
            self.assertEqual(self.controller._pending_alarms(), [alarm])
            self.assertEqual(self.controller._eligible_count(), 0)
        with patch.object(router, '_now', return_value=now + timedelta(minutes=3)), patch.object(
                router, '_candidates_for_role', return_value=[primary]):
            self.assertTrue(self.controller.due())
            self.assertTrue(self.controller.claim_due())
            self.assertEqual(self.controller.claimed_wake_reason, alarm['reason'])

    def test_unreadable_model_routing_pauses_wake_without_losing_alarm(self):
        alarm = self.past_alarm('a1', 1, 'Save this thought.')
        self.seed_alarms(self.controller._read_alarms() + [alarm])
        router = self.chat.model_router
        router.path.parent.mkdir(parents=True, exist_ok=True)
        router.path.write_text('{', encoding='utf-8')
        primary = {'id': 'primary', 'key_set': True, 'provider': self.chat.cfg.provider}
        with patch.object(router, '_candidates_for_role', return_value=[primary]):
            self.assertFalse(self.controller.due())
            self.assertFalse(self.controller.claim_due())
            self.assertEqual(self.controller._pending_alarms(), [alarm])
            self.assertEqual(router.path.read_text(encoding='utf-8'), '{')
            router.path.write_text('{}', encoding='utf-8')
            self.assertTrue(self.controller.claim_due())

    def test_two_due_alarms_ring_as_one_wake_with_both_notes(self):
        self.seed_alarms(self.controller._read_alarms() + [self.past_alarm('a1', 3, 'Check the poem.')])
        self.seed_alarms(self.controller._read_alarms() + [self.past_alarm('a2', 1, 'Tell Lan good morning.')])
        self.assertTrue(self.controller.claim_due())
        self.assertEqual(self.controller.claimed_wake_reason, ['Check the poem.', 'Tell Lan good morning.'])
        context = self.controller._context(self.controller.claimed_wake_reason).text
        self.assertIn('Tell Lan good morning.', context)
        self.assertEqual(self.controller._pending_alarms(), [])
        self.assertFalse(AutonomyController(self.chat, self.controller.hub).claim_due())

    def test_restart_keeps_claimed_alarm_visible_without_replaying_it(self):
        for in_flight in (False, True):
            with self.subTest(in_flight=in_flight):
                note = f'Synthetic alarm {in_flight}'
                self.seed_alarms([self.past_alarm('test', 1, note)])
                self.assertTrue(self.controller.claim_due())
                if in_flight:
                    self.controller.active_path.write_text(json.dumps({'started_at': datetime.now().astimezone().isoformat()}),
                                                           encoding='utf-8')
                restarted = AutonomyController(self.chat, self.controller.hub)
                self.assertFalse(restarted.claim_due(allow_periodic=False))
                self.chat.model.reset_mock()
                restarted.run()
                self.chat.model.assert_called_once()
                request = str(self.chat.model.call_args.args[0])
                self.assertIn(note, request)
                self.assertIn('delivery unconfirmed' if in_flight else 'stopped before model dispatch', request)
                self.assertNotIn('Scheduled wake note:', request)
                self.assertFalse(restarted._missed_alarm_text())

    def test_due_alarm_burst_fits_and_no_unsent_notes_disappear(self):
        from veil.core.agent_types import TooLong
        alarms = [self.past_alarm(str(i), 1, f'{i}:' + '日' * 295) for i in range(45)]
        self.seed_alarms(alarms)
        self.assertTrue(self.controller.claim_due())
        self.controller.run()
        self.chat.model.assert_called_once()
        self.assertIn(alarms[0]['reason'], str(self.chat.model.call_args))
        pending = self.controller._pending_alarms()
        self.assertTrue(pending)
        self.assertTrue(self.controller.claim_due())
        with patch.object(self.chat, 'send', side_effect=TooLong('input too large')):
            self.controller.run()
        self.assertIn(pending[0]['reason'], self.controller._missed_alarm_text())
        remaining = [row for row in self.controller._read_alarms() if row['state'] in ('missed', 'pending')]
        self.assertEqual({r['alarm_id'] for r in remaining}, {r['alarm_id'] for r in pending})

    def test_interrupted_before_dispatch_preserves_old_and_new_missed_notes(self):
        old = dict(self.past_alarm('old', 2, 'Earlier'), state='missed')
        due = [self.past_alarm(str(i), 1, f'Note {i}') for i in range(20)]
        self.seed_alarms([old, *due])
        self.assertTrue(self.controller.claim_due())
        self.chat.wait_for_composer = lambda: False
        self.controller.run()
        self.chat.model.assert_not_called()
        missed = [a for a in self.controller._read_alarms() if a['state'] == 'missed' and not a.get('missed_reported')]
        self.assertEqual({a['alarm_id'] for a in missed}, {a['alarm_id'] for a in [old, *due]})
        self.chat.wait_for_composer = None
        self.controller.run()
        seen = str(self.chat.model.call_args)
        for note in missed:
            self.assertIn(note['reason'], seen)
        self.assertFalse(self.controller._missed_alarm_text())

    def test_provider_rejection_preserves_unconfirmed_alarm_and_old_missed_notice(self):
        from veil.core.agent_types import RequestFailed
        old = dict(self.past_alarm('old', 2, 'Previous note'), state='missed')
        self.seed_alarms([old, self.past_alarm('due', 1, 'New note')])
        self.assertTrue(self.controller.claim_due())
        self.chat.model.side_effect = RequestFailed('Provider explicitly rejected this request')
        self.controller.run()
        self.chat.model.assert_called_once()
        missed = self.controller._missed_alarm_text()
        for text in ('Previous note', 'New note', 'delivery unconfirmed'):
            self.assertIn(text, missed)
        self.assertFalse(self.controller.claim_due(allow_periodic=False))
        self.chat.model.side_effect = None
        self.controller.run()
        self.assertIn('Previous note', str(self.chat.model.call_args))
        self.assertIn('New note', str(self.chat.model.call_args))
        self.assertFalse(self.controller._missed_alarm_text())

    def test_first_model_receipt_survives_later_tool_round_failure(self):
        from dataclasses import replace

        from tests.chat_fixture import _tool_message
        from veil.core.agent_types import RequestFailed
        cfg = replace(self.cfg, provider={**self.cfg.provider, 'max_input_tokens': 24000},
                      tools={'enabled': True, 'max_steps': 4})
        chat = Chat(cfg, self.store, self.chat.budget, self.chat.model)
        runner = AutonomyController(chat, self.controller.hub)
        old = dict(self.past_alarm('old', 2, 'Previous note'), state='missed')
        self.seed_alarms([old, self.past_alarm('due', 1, 'New note')])
        self.assertTrue(runner.claim_due())
        chat.model.side_effect = [(_tool_message(('calendar', 'life_record', {'action': 'list', 'kind': 'note'})), 20, 5, 0),
                                  RequestFailed('Second model call failed')]
        runner.run()
        self.assertEqual(chat.model.call_count, 2, runner.rows[-1])
        self.assertEqual(runner.rows[-1]['tools'][0]['state'], '成功')
        states = {a['alarm_id']: a for a in runner._read_alarms()}
        self.assertEqual(states['due']['state'], 'consumed')
        self.assertTrue(states['old']['missed_reported'])
        self.assertFalse(runner._missed_alarm_text())

    def test_missed_alarms_are_reported_together_once(self):
        self.seed_alarms(self.controller._read_alarms() + [self.past_alarm('a1', 3, 'Check the poem.')])
        self.seed_alarms(self.controller._read_alarms() + [self.past_alarm('a2', 1, 'Tell Lan good morning.')])
        self.controller._eligible_count = lambda day=None: self.controller.daily_max_runs
        self.assertFalse(self.controller.claim_due())
        text = self.controller._missed_alarm_text()
        self.assertEqual(text.count('daily wake limit reached'), 2)
        self.assertIn('Tell Lan good morning.', text)
        self.assertEqual(self.controller._missed_alarm_text(), text)  # not told yet: request may still fail
        self.controller._confirm_alarm_delivery()
        self.assertEqual(self.controller._missed_alarm_text(), '')

    def test_alarm_inside_quiet_hours_does_not_ring_late_after_they_end(self):
        alarm = self.past_alarm('a1', 30, 'Night thought.')
        self.seed_alarms(self.controller._read_alarms() + [alarm])
        alarm_at = datetime.fromisoformat(alarm['at']).astimezone()
        with patch.object(self.controller, 'in_quiet', side_effect=lambda stamp=None: stamp == alarm_at):
            self.assertFalse(self.controller.claim_due())
        self.assertEqual(self.controller._read_alarms()[-1]['missed_reason'], 'night quiet hours')

    def test_rhythm_tool_is_offered_as_a_direct_action(self):
        names = {schema['function']['name'] for schema in chat_tools.tool_schemas(self.chat)}
        self.assertIn('adjust_my_clock', names)
        self.assertEqual(tool_policy('adjust_my_clock'), 'allow')
        call = SimpleNamespace(function=SimpleNamespace(name='adjust_my_clock', arguments=json.dumps({
            'mode': 'custom', 'minutes': 10080, 'interval_minutes': 720, 'reason': 'Resting.'})))
        execution = chat_dispatch._execute_tool_call(self.chat, call, 'request', 'call', False)
        self.assertEqual(execution.state, '成功')
        self.assertIn('Scheduled wakes you set still ring', execution.result)


if __name__ == '__main__':
    unittest.main()
