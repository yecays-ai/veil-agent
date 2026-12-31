"""Fictional Shortcut uploads, phone reads and owner-visible tool results."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tests import test_mobile_lan as mobile
from veil.phone_activity import maintain, query_history


def night(end, minutes, **fields):
    return (
        dict(
            metric='sleep',
            day=str(end.date()),
            unit='s',
            source='apple_health',
            complete=True,
            observed_at=end.isoformat(),
            value=dict(start=(end - timedelta(hours=9)).isoformat(), end=end.isoformat(), seconds=minutes * 60),
        )
        | fields
    )


class MetricsGatewayTests(unittest.TestCase):
    def setUp(self):
        self.client = mobile.MobileLanTest()
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder) / 'fixture'
        self.port, self.calls = self.enterContext(self.client.phone(folder))
        self.now = datetime(2026, 11, 30, 12).astimezone()
        self.clock = self.enterContext(patch('veil.phone_activity.time'))
        self.clock.time.side_effect = lambda: self.now.timestamp()
        self.key = self.admin('pair')['key']

    def admin(self, action, **body):
        status, _, out = self.client.request(self.port, '/api/mobile/activity', {'action': action, **body})
        self.assertEqual(status, 200, out)
        return json.loads(out)

    def report(self, status=200, **body):
        code, _, out = self.client.request(self.port, '/api/mobile/report', body, key=self.key)
        self.assertEqual(code, status, out)
        return json.loads(out)

    def dismiss_current(self):
        pending = self.admin('metrics_info')['rule']['due_items'][0]
        return self.admin('care', op='followup', followup_status='dismiss', version=pending['version'])

    def daily(self, metric, day, value, *, source='apple_health', complete=True):
        unit = {'steps': 'count', 'heart': 'bpm'}[metric]
        return dict(
            metric=metric,
            day=day,
            value=value,
            source=source,
            unit=unit,
            complete=complete,
            observed_at=self.now.isoformat(),
        )

    def test_legacy_pairing_migrates_once_and_cannot_revive_after_disable(self):
        from veil.life import life_metrics as m

        self.report(event='打开 地图')
        path = self.root / m.LEGACY_PHONE
        raw = json.dumps(m.phone(self.root))
        path.write_text(raw, encoding='utf-8')
        with m.database(self.root, write=True) as db:
            db.execute("DELETE FROM settings WHERE name='phone'")
        with patch('veil.phone_activity._save', side_effect=OSError):
            self.report(500, event='打开 邮件')
        self.assertEqual(path.read_text('utf-8'), raw)
        with patch('pathlib.Path.unlink', side_effect=PermissionError):
            self.assertEqual(self.client.request(self.port, '/api/mobile/activity', dict(action='disable'))[0], 500)
        self.assertEqual(self.admin('list')['key'], self.key)
        maintain(self.root)
        self.assertFalse(path.exists())
        self.report(event='离开 地图')
        self.assertIn('地图', query_history(self.root, {})[0])
        self.admin('disable')
        path.write_text(raw, encoding='utf-8')
        self.assertFalse(m.paired(self.root))
        self.report(403, event='打开 邮件')
        maintain(self.root)
        self.assertFalse(path.exists())

    def test_failed_clear_and_disable_roll_back_and_clear_rejects_old_reports(self):
        self.admin('metrics_settings', enabled=['steps'])
        self.report(metrics=self.daily('steps', '2026-11-29', 0))
        event = f'{(self.now - timedelta(minutes=5)).isoformat()}|位置 32,120'
        self.report(event=event)
        for action in ('clear', 'disable'):
            with patch('veil.phone_activity._save', side_effect=OSError('fixture')):
                self.assertEqual(self.client.request(self.port, '/api/mobile/activity', dict(action=action))[0], 500)
            self.assertEqual(self.admin('metrics_query', topic='steps')['current']['total'], 0)
            self.assertIn('32.000000', query_history(self.root, dict(topic='位置'))[0])
        self.admin('clear')
        self.assertEqual(self.report(event=event)['excluded'], 1)
        self.assertNotIn('32.000000', query_history(self.root, dict(topic='位置'))[0])

    def test_late_lock_withdraws_a_settled_interval_without_inventing_pwa_time(self):
        self.admin('metrics_settings', enabled=['usage'], apps=True)
        def event(seconds, text):
            return f'{(self.now - timedelta(seconds=seconds)).isoformat()}|{text}'
        self.report(event=event(300, '打开 电影') + '\n' + event(60, '离开'))
        lock = event(250, '已锁定')
        self.now += timedelta(days=1)
        maintain(self.root)
        before = self.admin('metrics_query', topic='usage')['current']
        self.assertEqual(before['recorded_seconds'], 240)
        self.assertIsNone(before['chat_seconds'])
        self.report(event=lock)
        self.assertEqual(self.admin('metrics_query', topic='usage')['current']['valid'], 0)
        result = json.loads(query_history(self.root, dict(view='stats', day='yesterday'))[0].splitlines()[2])
        self.assertIsNone(result['apps'][0]['seconds'])
        self.assertIsNone(result['veil_seconds'])

    def test_app_consent_does_not_rewrite_yesterday(self):
        self.admin('metrics_settings', enabled=['usage'])
        self.report(event='打开 地图')
        self.now += timedelta(minutes=2)
        self.report(event='离开 地图')
        self.now += timedelta(days=1)
        maintain(self.root)
        self.admin('metrics_settings', apps=True)
        self.report(event='打开 邮件')
        self.now += timedelta(minutes=2)
        self.report(event='离开 邮件')
        self.assertNotIn('地图', str(self.admin('metrics_query', topic='usage')))
        self.now += timedelta(minutes=1)
        self.admin('metrics_settings', apps=False)
        maintain(self.root)
        self.admin('metrics_settings', apps=True)
        self.assertIn('邮件', str(self.admin('metrics_query', topic='usage')))

    def test_heart_sample_after_range_and_pause_are_visible_to_peter(self):
        self.admin('metrics_settings', enabled=['heart'])
        row = self.daily('heart', '2026-11-29', dict(min=51, max=83))
        self.report(400, metrics=dict(row, value=dict(min=51, latest=79)))
        self.report(400, metrics=dict(row, value=dict(min=51, max=83, latest=99)))
        for hour in (10, 9):
            value = dict(latest=70 + hour, measured_at=self.now.replace(hour=hour).isoformat())
            self.report(metrics=self.daily('heart', '2026-11-30', value))
            self.now += timedelta(minutes=1)
        self.assertEqual(self.admin('metrics_query', topic='heart')['current']['last_sample']['bpm'], 80)
        self.admin('metrics_delete', metric='heart', day='2026-11-30')
        self.report(metrics=row)
        self.report(metrics=dict(row, value=dict(latest=79, measured_at=(self.now-timedelta(days=1)).isoformat())))
        self.admin('metrics_settings', paused=True)
        result = json.loads(query_history(self.root, dict(view='summary', topic='heart'))[0].splitlines()[2])
        self.assertEqual(result['current']['last_sample']['bpm'], 79)
        self.assertEqual(result['current']['max'], 83)
        self.assertTrue(result['sync']['paused'])

    def test_heart_range_and_sample_merge_in_either_order(self):
        self.admin('metrics_settings', enabled=['heart'])
        for i, reverse in enumerate((False, True, False, True), 1):
            stamp = self.now - timedelta(days=i)
            day = str(stamp.date())
            point = self.daily('heart', day, dict(latest=72, measured_at=stamp.isoformat()))
            limits = self.daily('heart', day, dict(min=50, max=90))
            limits['observed_at'] = (self.now - timedelta(minutes=2 if i <= 2 else 0)).isoformat()
            self.report(metrics=[limits, point] if reverse else [point, limits])
            row = self.admin('metrics_query', topic='heart', date_from=day, date_to=day)['rows'][0]
            self.assertTrue(row['complete'])
            self.assertEqual((row['min'], row['max'], row['latest'], row['measured_at']), (50, 90, 72, stamp.isoformat()))

        combined = dict(limits['value'], latest=75, measured_at=(stamp + timedelta(minutes=1)).isoformat())
        self.report(metrics=dict(limits, value=combined))
        self.report(400, metrics=dict(limits, value=dict(combined, min=51)))
        self.assertEqual(self.admin('metrics_query', topic='heart', date_from=day, date_to=day)['rows'][0]['latest'], 75)

    def test_isolated_daytime_stage_waits_for_confirmation(self):
        self.now = self.now.replace(hour=15)
        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', goal_minutes=420, nights=1, time='00:00')
        job = self.report(sync=dict(metric='daily', source='watch'))['jobs'][0]
        self.report(metrics=dict(job['row'], value='2026年11月30日 11:59→2026年11月30日 12:29 Core'))
        page = self.admin('metrics_query', topic='sleep')
        self.assertEqual(page['current']['valid'], 0)
        self.assertNotIn('due_items', self.admin('metrics_info')['rule'])
        row = page['rows'][0]
        self.admin('metrics_main', day=row['day'], start=row['choices'][0]['start'], observed_at=row['observed_at'])
        self.assertEqual(self.admin('metrics_query', topic='sleep')['current']['mean_seconds'], 1800)

    def test_late_fragment_cannot_replace_the_whole_night(self):
        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', goal_minutes=420, nights=1, time='00:00')
        full = '2026年11月29日 23:00→2026年11月30日 02:00 Core\n2026年11月30日 02:00→2026年11月30日 08:00 Deep'
        part = '2026年11月30日 07:30→2026年11月30日 08:00 Deep'
        for value in (full, part):
            self.now += timedelta(minutes=1)
            self.report(metrics=night(self.now, 0, value=value))
            row = self.admin('metrics_query', topic='sleep')['rows'][0]
            if value == part:
                self.assertEqual([r['seconds'] for r in row['choices']], [32400, 1800])
            else:
                self.assertEqual(row['seconds'], 32400)
            self.assertNotIn('due_items', self.admin('metrics_info')['rule'])

        self.admin('metrics_main', day=row['day'], start=row['choices'][0]['start'], observed_at=row['observed_at'])
        self.assertEqual(self.admin('metrics_query', topic='sleep')['current']['mean_seconds'], 32400)

    def test_edit_does_not_resume_a_paused_agreement(self):
        from veil.life import life_care

        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', goal_minutes=420, nights=1, time='19:00')
        self.admin('care', op='followup', followup_status='paused')
        self.report(metrics=night(self.now, 300))
        for edit in [dict(time='00:00'), dict(goal_minutes=450)]:
            self.assertTrue(self.admin('care', op='update', **edit)['paused'])
            self.assertNotIn('commitment due', life_care.wake_hint(self.root, self.now))
        self.assertTrue(self.admin('care', op='followup', followup_status='active')['due_items'])

    def test_independent_due_items_reject_stale_acknowledgement(self):
        from veil.life import life_care
        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', goal_minutes=420, nights=1, time='00:00')
        self.report(metrics=night(self.now, 300))
        until = self.now + timedelta(minutes=1)
        self.admin('care', op='followup', followup_status='scheduled', snoozed_until=until.isoformat())
        self.now += timedelta(minutes=2)
        for rule in (self.admin('metrics_info')['rule'], self.admin('care', op='list')):
            self.assertEqual([v['reason'] for v in rule['due_items']], ['short_sleep', 'review'])
        hint = life_care.wake_hint(self.root, self.now)
        self.assertIn('short_sleep', hint)
        self.assertIn('review', hint)
        old = self.admin('metrics_info')['rule']['due_items'][0]
        self.report(metrics=night(self.now, 480))
        for change in [dict(followup_status='completed'), dict(followup_status='dismiss', version=old['version'])]:
            code, _, _ = self.client.request(self.port, '/api/mobile/activity', dict(action='care', op='followup', **change))
            self.assertEqual(code, 400)
        self.assertEqual(self.admin('metrics_info')['rule']['due_items'][0]['reason'], 'review')

    def test_legacy_pending_and_disabled_history_survive_reopening(self):
        from veil.life import life_care, life_metrics

        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', goal_minutes=420, nights=1, time='00:00')
        self.report(metrics=night(self.now, 300))
        with life_metrics.database(self.root, write=True) as db:
            old = life_metrics.get(db, 'care')
            old['pending'] = old.pop('due_items')[0]
            old['pending'].pop('id')
            old.pop('short_due')
            life_metrics.save(db, 'care', old)
        self.assertIn('short_sleep', life_care.wake_hint(self.root, self.now))
        self.admin('metrics_settings', enabled=[])
        self.assertEqual(self.admin('metrics_query', topic='sleep')['current']['mean_seconds'], 18000)
        self.assertFalse(life_care.wake_hint(self.root, self.now))
        self.admin('metrics_settings', enabled=['sleep'])
        self.assertEqual(len(self.admin('metrics_info')['rule']['due_items']), 1)

    def test_weather_aliases_preserve_custom_names_and_expire(self):
        for label in ('位置天气', '位置与天气'):
            self.report(event=f'快照 {label}\n虚构天气 多云')
            for topic in ('位置天气', '位置与天气', '天气', '位置'):
                self.assertIn('虚构天气', query_history(self.root, dict(topic=topic))[0])
        self.report(event='记录 天气 自定义笔记')
        result = query_history(self.root, dict(topic='天气'))[0]
        self.assertIn('自定义笔记', result)
        self.assertNotIn('虚构天气', result)
        self.now += timedelta(days=7)
        self.assertIn('需要手机单独上报', query_history(self.root, dict(topic='天气'))[0])

    def test_phone_and_chat_keep_snapshot_after_long_term_opt_in_and_retry(self):
        self.report(event='快照 睡眠 2026年11月30日 00:00 → 2026年11月30日 07:00 核心睡眠')
        self.admin('metrics_settings', enabled=['sleep', 'steps'])
        self.assertIn('快照 睡眠', query_history(self.root, {})[0])
        self.assertEqual(self.admin('list')['rows'][0]['title'], '睡眠')
        self.report(event='打开 地图')
        self.assertNotIn('快照 睡眠', query_history(self.root, {})[0])
        row = self.daily('steps', '2026-11-29', 200)
        self.report(metrics=row)
        self.report(400, metrics=dict(row, unit='bad'))
        self.assertTrue(self.admin('metrics_query', topic='steps')['sync']['error'])
        self.assertEqual(self.report(metrics=row)['items'][0]['status'], 'duplicate')
        self.assertFalse(self.admin('metrics_query', topic='steps')['sync']['error'])

    def test_usage_history_begins_at_consent_until_a_day_is_explicitly_restored(self):
        self.now -= timedelta(days=1)
        self.report(event='打开 地图')
        self.now += timedelta(minutes=10)
        self.report(event='离开 地图')
        self.now += timedelta(days=1)
        self.admin('metrics_settings', enabled=['usage'])
        result = self.admin('metrics_query', topic='usage')
        self.assertEqual(result['sync']['since'], str(self.now.date()))
        self.assertFalse(result['current']['valid'])
        self.admin('metrics_restore', metric='usage', day='2026-11-29')
        self.assertEqual(self.admin('metrics_query', topic='usage')['current']['recorded_seconds'], 600)

    def test_scheduling_a_review_neither_swallows_nor_is_cleared_by_a_short_night(self):
        from veil.life import life_care

        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', goal_minutes=420, nights=1, time='09:00')

        def schedule(days):
            date = (self.now + timedelta(days=days)).isoformat()
            return self.admin('care', op='followup', followup_status='scheduled', snoozed_until=date)

        schedule(5)
        self.report(metrics=night(self.now, 330))
        self.assertEqual(self.admin('metrics_info')['rule']['due_items'][0]['reason'], 'short_sleep')
        self.assertEqual(schedule(7)['due_items'][0]['reason'], 'short_sleep')
        result = self.dismiss_current()
        self.now += timedelta(days=7)
        self.assertEqual(result['review'], self.now.isoformat())
        self.report(metrics=night(self.now, 450))
        self.assertIn('review, 2026-12-07', life_care.wake_hint(self.root, self.now))
        self.admin('metrics_delete', metric='sleep')
        self.assertFalse(self.admin('metrics_info')['settings']['care'])

    def test_review_precedes_evening_reminder_and_snoozing_does_not_move_another_review(self):
        from veil.life import life_care

        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', goal_minutes=420, nights=1, time='20:00')
        self.report(metrics=night(self.now, 320))

        def follow(state, until):
            return self.admin('care', op='followup', followup_status=state, snoozed_until=until.isoformat())

        follow('scheduled', self.now.replace(hour=13))
        self.now = self.now.replace(hour=14)
        self.assertIn('review, 2026-11-30', life_care.wake_hint(self.root, self.now))
        self.dismiss_current()
        self.assertNotIn('commitment due', life_care.wake_hint(self.root, self.now))
        self.now = self.now.replace(hour=20)
        self.assertIn('short_sleep', life_care.wake_hint(self.root, self.now))
        next_week = self.now + timedelta(days=7)
        earlier = follow('scheduled', next_week)
        later = follow('snoozed', self.now + timedelta(hours=1))
        self.assertEqual(later['review'], next_week.isoformat())
        self.assertTrue(earlier['due_items'][0]['ref'])
        self.assertNotIn('due_items', later)
        self.assertNotIn('commitment due', life_care.wake_hint(self.root, self.now))
        self.now += timedelta(hours=1)
        self.assertIn('short_sleep', life_care.wake_hint(self.root, self.now))
        self.assertEqual(
            self.dismiss_current()['review'], next_week.isoformat()
        )

    def test_month_replay_correction_and_late_day_agree_across_both_readers(self):
        values = (
            [348 if day not in (3, 9) else None for day in range(1, 17)]
            + [420] * 7
            + [390, 420, None, 432, 330, 336, 324]
        )
        days = [night(self.now.replace(day=i, hour=7), v) for i, v in enumerate(values, 1) if v is not None]
        self.report(400, metrics=days)
        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.now = self.now.replace(day=1)
        self.admin('care', op='create', nights=3, goal_minutes=420, time='00:00')
        self.now = self.now.replace(day=30)
        self.report(400, metrics=[days[0], dict(days[1], unit='kg')])
        params = {'topic': '睡眠', 'period': 'this_month'}

        def both(**kwargs):
            args = params | kwargs
            page = self.admin('metrics_query', **args)
            text, state, label = query_history(self.root, dict(view='summary', **args))
            self.assertEqual((state, label), ('成功', '睡眠'))
            stats = json.loads(text.splitlines()[2])
            self.assertEqual(page['current'], stats['current'])
            return stats['current']

        self.assertFalse(both()['valid'])
        self.assertTrue(self.report(metrics=days)['ok'])
        self.assertEqual(both()['missing'], ['2026-11-03', '2026-11-09', '2026-11-26'])
        self.assertEqual(both()['mean_seconds'], 372 * 60)
        self.assertEqual((both()['below'], both()['streak']), (18, 3))
        self.assertEqual((both(period='7d')['valid'], both(period='7d')['below']), (6, 4))
        self.assertIn('due_items', self.admin('metrics_info')['rule'])
        self.assertTrue(all(r['status'] == 'duplicate' for r in self.report(metrics=days[-1:] * 20)['items']))
        revised = night(self.now.replace(hour=7), 432, observed_at=self.now.isoformat())
        self.assertEqual(self.report(metrics=[revised, days[-1]])['items'][1]['status'], 'older')
        self.assertEqual(both()['mean_seconds'], 376 * 60)
        self.assertEqual(both()['streak'], 0)
        self.assertNotIn('due_items', self.admin('metrics_info')['rule'])
        self.assertEqual(both(period='7d')['mean_seconds'], 390 * 60)
        self.report(metrics=[night(self.now.replace(day=26, hour=7), 420)])
        self.assertEqual(both(period='7d')['total_seconds'], 2760 * 60)
        self.admin('metrics_delete', metric='sleep', day=revised['day'])
        self.assertEqual(self.report(metrics=[revised])['items'][0]['status'], 'excluded')
        self.assertNotIn(revised['day'], self.report(sync=dict(metric='sleep', source='apple_health'))['dates'])
        self.admin('metrics_restore', metric='sleep', day=revised['day'])
        self.assertEqual(self.report(metrics=[revised])['items'][0]['status'], 'added')
        self.assertNotIn('25920', str(self.admin('list')))
        self.assertEqual(self.calls, [])
        self.admin('clear')
        self.assertFalse(both()['valid'])
        self.report(event=f'{(self.now - timedelta(minutes=1)).isoformat()}|打开 旧记录\n前台 VEIL')
        self.assertEqual([r['title'] for r in self.admin('list')['rows']], ['VEIL'])
        self.report(400, metrics=days)
        self.admin('disable')
        self.report(403, metrics=days)
        self.assertEqual(query_history(self.root, dict(view='summary', **params))[1], '被拒绝')

    def test_segments_expire_and_raw_samples_never_enter_the_database(self):
        self.admin('metrics_settings', enabled=['sleep', 'heart'])
        day = '2026-11-30'

        def at(clock):
            return f'{day}T{clock}:00+08:00'

        stages = [
            dict(start=at(a), end=at(b), stage=kind)
            for a, b, kind in (
                ('00:50', '03:15', 'In Bed'),
                ('01:00', '03:00', 'Asleep'),
                ('01:00', '02:00', 'Core'),
                ('02:00', '02:15', 'Awake'),
                ('02:15', '03:00', 'Deep'),
            )
        ]
        samples = [dict(at=at(t), bpm=v) for t, v in [('01:01', 61), ('02:10', 123.4567), ('02:45', 79)]]
        self.report(metrics=[night(self.now, 0, value={'stages': stages, 'samples': samples, 'nap_seconds': 600})])
        info = dict(topic='睡眠', date_from=day, date_to=day)
        row = self.admin('metrics_query', **info)['rows'][0]
        self.assertEqual((row['seconds'], row['awake'], row['sleep_hr']['max']), (6300, 900, 79))
        self.assertEqual(len(row['segments']), 5)
        self.admin('metrics_delete', metric='heart')
        self.assertNotIn('sleep_hr', self.admin('metrics_query', **info)['rows'][0])
        self.assertNotIn(b'123.4567', (self.root / 'life-metrics.db').read_bytes())
        self.now += timedelta(days=8)
        maintain(self.root)
        row = self.admin('metrics_query', **info)['rows'][0]
        self.assertNotIn('segments', row)
        self.assertIn('6300', query_history(self.root, dict(topic='睡眠', day=day))[0])

    def test_old_shortcuts_do_not_store_samples_or_swallow_events(self):
        self.now -= timedelta(days=1)
        self.report(event='记录 睡眠 旧内容')
        self.now += timedelta(days=1)
        sleep = (
            '快照 睡眠\n2026年11月30日 00:50→2026年11月30日 03:15 In Bed\n'
            '2026年11月30日 01:00→2026年11月30日 02:00 Core\n'
            '2026年11月30日 02:00→2026年11月30日 02:15 Awake\n'
            '2026年11月30日 02:15→2026年11月30日 03:00 Deep\n'
        )
        self.report(
            event=sleep + '  睡眠心率样本\n2026年11月30日 01:10|61\n2026年11月30日 02:05|123\n2026年11月30日 02:23|79'
        )
        text = query_history(self.root, {'topic': '睡眠'})[0]
        self.assertIn('1 小时45 分', text)
        self.assertIn('61–79', text)
        self.assertNotIn(b'|123', (self.root / 'life-metrics.db').read_bytes())
        self.assertIn('旧内容', query_history(self.root, {'topic': '睡眠', 'day': 'yesterday'})[0])
        self.report(400, event='快照 步数 100\n打开 地图\n记录 天气 晴')
        self.report(400, event='打开 地图\n快照 步数 100')
        self.report(event='快照 睡眠\n2026年11月30日 01:00→2026年11月30日 02:00 In Bed')
        self.assertNotIn('睡眠 0 秒', query_history(self.root, {'topic': '睡眠'})[0])
        self.assertEqual(query_history(self.root, {'topic': '睡眠', 'day': '2026-02-31'})[1], '被拒绝')

    def test_usage_before_expiry_and_retained_daily_data(self):
        self.admin('metrics_settings', enabled=['usage', 'steps'], apps=True)
        self.report(event='打开 地图')
        self.now += timedelta(minutes=12)
        self.report(event='离开 地图')
        self.now += timedelta(days=10)
        with patch('veil.phone_activity._settle_usage', side_effect=AssertionError('read triggered settlement')):
            self.assertFalse(self.admin('list')['rows'])
            self.admin('stats')
            self.admin('metrics_query', topic='usage')
        self.report(event='打开 新应用')
        data = self.admin('metrics_query', topic='usage', period='30d', app='地图')
        self.assertEqual(data['current']['recorded_seconds'], 720)
        self.assertEqual(data['current']['app']['opens'], 1)
        self.admin('metrics_settings', apps=False)
        hidden = self.admin('metrics_query', topic='usage', period='30d', app='地图')
        self.assertNotIn('opens', hidden['current']['app'])
        self.assertEqual(hidden['current']['app']['covered_days'], 0)
        self.assertNotIn('地图', str(self.admin('list')))
        step = self.daily('steps', '2026-11-30', 2400, source='watch')
        self.report(metrics=[step, dict(step, source='phone', value=2200)])
        report = self.admin('metrics_query', topic='steps', period='30d')
        self.assertFalse(report['current']['valid'])
        self.assertIsNone(report['sync']['last_complete'])
        self.assertFalse(report['settings']['apps'])
        self.admin('metrics_settings', metric='steps', source='watch', day='2026-11-30')
        self.assertEqual(self.admin('metrics_query', topic='steps', period='30d')['current']['total'], 2400)
        self.admin('metrics_settings', paused=True)
        self.report(400, metrics=[step])
        self.report(400, event='打开 暂停')

    def test_cross_midnight_usage_finishes_even_while_paused_and_stays_deleted(self):
        self.admin('metrics_settings', enabled=['usage'], apps=True)
        self.now = self.now.replace(hour=23, minute=50)
        self.report(event='打开 地图')
        self.now += timedelta(minutes=20)
        self.report(event='离开 地图')
        self.admin('metrics_settings', paused=True)
        self.now += timedelta(days=1)
        maintain(self.root)
        self.admin('metrics_settings', paused=False)
        data = self.admin('metrics_query', topic='usage', period='7d')
        self.assertEqual([r['recorded_seconds'] for r in data['rows']], [600, 600])
        self.assertEqual(data['current']['valid'], 2)
        self.report(event='打开 邮件')
        self.now += timedelta(minutes=10)
        self.report(event='离开 邮件')
        self.admin('metrics_delete', metric='usage')
        self.admin('metrics_settings', enabled=['usage'])
        self.report(event='打开 浏览器')
        self.assertFalse(self.admin('metrics_query', topic='usage')['rows'])

    def test_delete_usage_clips_completed_visits_and_blocks_app_and_pwa_replays(self):
        self.admin('metrics_settings', enabled=['usage'], apps=True)
        self.now = self.now.replace(hour=23, minute=50)
        start = self.now
        self.now += timedelta(minutes=40)
        event = f'{start.isoformat()}|打开 阅读\n{(start + timedelta(minutes=20)).isoformat()}|离开 阅读'
        self.report(event=event)
        sample = dict(session='fictional-session', view='chat', at=start.timestamp())
        self.admin('pwa_view', **sample)
        self.admin('pwa_view', session=sample['session'], view='hidden', at=(start + timedelta(minutes=20)).timestamp())
        self.report(event='打开 地图')
        self.now += timedelta(minutes=10)
        self.report(event='离开 地图')
        self.admin('metrics_delete', metric='usage', day=str(start.date()))
        self.report(event=event)
        self.assertFalse(self.admin('pwa_view', **sample)['ok'])
        self.assertFalse(self.admin('list')['yesterday'])
        self.assertEqual(self.admin('stats')['stats']['chat_seconds'], 600)
        self.now += timedelta(days=1)
        maintain(self.root)
        (row,) = self.admin('metrics_query', topic='usage')['rows']
        self.assertEqual((row['recorded_seconds'], row['chat_seconds']), (1200, 600))
        self.admin('metrics_delete', metric='usage', day=row['day'])
        self.report(event=f'{(self.now - timedelta(days=1)).isoformat()}|打开 地图\n电量 50')
        self.assertNotIn('地图', query_history(self.root, dict(day='yesterday'))[0])
        self.assertIn('50', str(self.admin('list')['rows']))

    def test_deleted_cross_midnight_heart_range_stays_gone_on_replay(self):
        self.admin('metrics_settings', enabled=['heart', 'sleep'])
        stage = dict(start='2026-11-29T23:00+08:00', end='2026-11-30T06:00+08:00', stage='Core')
        row = night(self.now, 0, value=dict(stages=[stage], samples=[dict(at='2026-11-29T23:30+08:00', bpm=91)]))
        self.report(metrics=row)
        self.assertIn('sleep_hr', query_history(self.root, dict(topic='睡眠', day='today'))[0])
        self.admin('metrics_delete', metric='heart', day='2026-11-29')
        self.assertNotIn('sleep_hr', str(self.admin('metrics_query', topic='sleep')))
        self.report(metrics=row)
        self.assertNotIn('sleep_hr', query_history(self.root, dict(topic='睡眠', day='today'))[0])

    def test_delete_late_snapshot_then_restore_only_requested_day(self):
        self.admin('metrics_settings', enabled=['sleep'])
        event = '快照 睡眠\n2026年11月29日 01:00→2026年11月29日 08:00 Core'
        self.report(event=event)
        self.admin('metrics_delete', metric='sleep', day='2026-11-29')
        self.assertNotIn('Core', query_history(self.root, dict(topic='睡眠', day='today'))[0])
        self.report(400, event=event)
        self.admin('metrics_delete', metric='sleep')
        self.admin('metrics_settings', enabled=['sleep'])
        self.admin('metrics_restore', metric='sleep', day='2026-11-28')
        sync = self.report(sync={'source': 'apple_health', 'metric': 'sleep'})
        self.assertEqual(sync['dates'], ['2026-11-28'])
        rows = [night(self.now.replace(day=i), 400) for i in (28, 29)]
        self.assertEqual([item['status'] for item in self.report(metrics=rows)['items']], ['added', 'excluded'])

    def test_missing_days_keep_an_unspoken_promise_until_evidence_changes(self):
        from veil.life import life_care

        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', nights=1, goal_minutes=420, time='00:00')
        self.report(metrics=[night(self.now, 330)])
        first = str(self.now.date())
        self.now += timedelta(days=1)
        self.report(metrics=[night(self.now, 180)])
        hint = life_care.wake_hint(self.root, self.now)
        self.assertIn('Sleep commitment due', hint)
        self.assertIn('Sleep log updated', hint)
        self.assertIn(str(self.now.date()), hint)
        self.now += timedelta(days=9)
        hint = life_care.wake_hint(self.root, self.now)
        self.assertIn(first, hint)
        self.assertIn('no recent sleep data', hint)
        self.report(metrics=[night(self.now, 465)])
        self.assertNotIn('due_items', self.admin('metrics_info')['rule'])

    def test_provisional_night_does_not_rearm_a_skipped_reminder(self):
        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', goal_minutes=420, nights=1, time='00:00')
        self.report(metrics=[night(self.now, 360)])
        self.dismiss_current()
        self.now += timedelta(days=1)
        self.report(metrics=[night(self.now, 360, complete=False)])
        self.report(metrics=[night(self.now, 360, observed_at=(self.now + timedelta(seconds=1)).isoformat())])
        rule = self.admin('metrics_info')['rule']
        self.assertNotIn('acknowledged', rule)
        self.assertNotIn('due_items', rule)

    def test_skipped_streak_does_not_swallow_a_new_streak_after_a_gap(self):
        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', goal_minutes=420, nights=2, time='00:00')
        for day in (0, 1, 5, 6):
            self.now = datetime(2026, 11, 30, 12).astimezone() + timedelta(days=day)
            self.report(metrics=night(self.now, 360))
            rule = self.admin('metrics_info')['rule']
            self.assertEqual('due_items' in rule, day in (1, 6))
            if day == 1:
                self.dismiss_current()
        self.assertNotIn('acknowledged', rule)

    def test_new_episode_in_same_batch_and_source_switch(self):
        self.admin('metrics_settings', enabled=['sleep', 'steps'], care=True)
        self.admin('care', op='create', goal_minutes=420, nights=1, time='00:00')
        self.report(metrics=[night(self.now, 360)])
        first = self.admin('metrics_info')['rule']['due_items'][0]
        self.dismiss_current()
        self.now += timedelta(days=2)
        self.report(metrics=[night(self.now - timedelta(days=1), 480), night(self.now, 360)])
        rule = self.admin('metrics_info')['rule']
        self.assertNotEqual(rule['due_items'][0]['ref'], first['ref'])
        self.assertNotIn('acknowledged', rule)
        step = self.daily('steps', '2026-11-30', 2400, source='phone')
        self.report(metrics=[step, dict(step, source='watch', value=2500), dict(step, day='2026-12-01')])
        self.admin('metrics_settings', metric='steps', source='watch', day='2026-11-30')
        result = self.admin('metrics_query', topic='steps')
        self.assertEqual(result['rows'][0]['available_sources'], ['phone'])
        self.admin('metrics_settings', metric='steps', source='phone', day='2026-12-01')
        self.assertEqual(self.admin('metrics_query', topic='steps')['current']['total'], 4900)

    def test_real_offsets_midnight_and_overlapping_days_only(self):
        self.admin('metrics_settings', enabled=['sleep', 'steps'])
        sleep = night(
            self.now,
            60,
            day='2026-11-01',
            value={'start': '2026-10-31T23:30:00-04:00', 'end': '2026-11-01T07:30:00-05:00', 'seconds': 9 * 3600},
        )
        second = dict(
            sleep,
            day='2026-11-02',
            value={'start': '2026-11-02T00:30:00-05:00', 'end': '2026-11-02T07:30:00-05:00', 'seconds': 7 * 3600},
        )
        step = self.daily('steps', '2026-10-31', 5555, source='watch')
        self.report(metrics=[sleep, second, step])
        summary = self.admin('metrics_query', topic='sleep', period='this_month', compare='steps')
        self.assertEqual(summary['current']['mean_bedtime'], '00:00')
        self.assertEqual(summary['current']['mean_seconds'], 28800)
        self.assertEqual(summary['overlap']['count'], 1)
        self.assertEqual(summary['overlap']['pairs'][0][2:4], ['2026-10-31', 5555])
        self.report(400, metrics=[dict(sleep, value={**sleep['value'], 'seconds': 9 * 3600 + 1})])

    def test_gap_and_old_upload_do_not_create_a_past_due_reminder(self):
        self.now = self.now.replace(day=1)
        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', goal_minutes=420, nights=3, time='00:00')
        self.now = self.now.replace(day=30)
        self.report(metrics=[night(self.now.replace(day=d), 360) for d in (2, 3, 4, 27, 28, 30)])
        self.assertNotIn('due_items', self.admin('metrics_info')['rule'])
        self.assertEqual(self.admin('metrics_info')['rule']['streak'], 1)
        self.report(metrics=[night(self.now.replace(day=29), 360)])
        self.assertIn('due_items', self.admin('metrics_info')['rule'])
        self.admin('care', op='followup', followup_status='cancelled')
        self.assertTrue(self.admin('metrics_info')['rule']['cancelled'])
        self.report(metrics=[night(self.now.replace(day=29), 360)])
        self.assertNotIn('due_items', self.admin('metrics_info')['rule'])

    def test_deleting_original_trigger_reanchors_unspoken_time(self):
        from veil.life import life_care

        self.now = self.now.replace(day=29, hour=8)
        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', nights=1, goal_minutes=420, time='09:00')
        self.report(metrics=night(self.now, 300))
        self.now = self.now.replace(day=30, hour=6)
        self.report(metrics=night(self.now, 360))
        self.admin('metrics_delete', metric='sleep', day='2026-11-29')
        self.assertNotIn('care_ref=', life_care.wake_hint(self.root, self.now))
        self.assertIn('short_sleep, 2026-11-30', life_care.wake_hint(self.root, self.now.replace(hour=9)))

    def test_old_promise_survives_unrelated_backfill_but_rechecks_recovery(self):
        from veil.life import life_care, life_metrics

        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', goal_minutes=420, nights=1, time='00:00')
        start = self.now
        self.report(metrics=night(start, 300))
        first = self.admin('metrics_info')['rule']['due_items'][0]
        self.now += timedelta(days=3650)
        self.report(metrics=[night(start + timedelta(days=i), 300) for i in range(1, 101)])
        with life_metrics.database(self.root, write=True) as db:
            _, items, _, rows = life_care.evaluate(db, self.now)
            self.assertEqual(items, [first])
            self.assertFalse(rows)
        self.report(metrics=night(start + timedelta(days=30), 480, observed_at=self.now.isoformat()))
        self.assertNotIn('due_items', self.admin('metrics_info')['rule'])

    def test_late_review_uses_the_latest_complete_night_since_the_requested_date(self):
        self.admin('metrics_settings', enabled=['sleep'], care=True)
        target = self.now + timedelta(days=1)
        self.admin('care', op='followup', followup_status='snoozed', snoozed_until=target.isoformat())
        self.now += timedelta(days=20)
        self.report(metrics=[night(target, 430), night(self.now, 200, complete=False)])
        args = dict(view='summary', topic='sleep')
        self.assertNotIn('care_ref', query_history(self.root, args, autonomy=True)[0])
        self.assertIn('care_ref', query_history(self.root, dict(args, period='30d'), autonomy=True)[0])

    def test_same_night_from_legacy_and_automatic_sources_is_not_a_conflict(self):
        from veil.life import life_metrics, phone_health

        self.admin('metrics_settings', enabled=['sleep', 'heart'])
        text = '2026年11月29日 23:00→2026年11月30日 06:00 Core'
        day = str(self.now.date())
        old = phone_health.text_sleep(text)
        old.update(confirmed=True, nap_seconds=0, sleep_hr=dict(min=59, max=90, count=47))
        with life_metrics.database(self.root, write=True) as db:
            life_metrics.upsert(
                db, life_metrics.prefs(db), 'sleep', day, 'legacy', self.now, True, old, self.now.timestamp()
            )
        self.now += timedelta(minutes=1)
        self.report(metrics=[night(self.now, 0, value=text)])
        row = self.admin('metrics_query', topic='sleep')['rows'][0]
        self.assertTrue(row['complete'])
        self.assertEqual(row['sources'], ['apple_health'])
        self.assertCountEqual(row['available_sources'], ['apple_health', 'legacy'])
        visible = query_history(self.root, dict(topic='睡眠', day='today'))[0]
        self.assertIn('25200', visible)
        self.assertNotIn('来源冲突', visible)
        self.now += timedelta(minutes=1)
        self.report(metrics=[night(self.now, 0, value=text.replace('06:00', '07:00'))])
        self.assertIn('来源冲突', query_history(self.root, dict(topic='睡眠', day='today'))[0])

    def test_legacy_sleep_uses_wake_day_and_repairs_old_mixed_batch(self):
        from veil.life import life_metrics, phone_health

        self.admin('metrics_settings', enabled=['sleep'])
        old = '2026年11月29日 00:30→2026年11月29日 07:12 Core'
        today = '2026年11月30日 00:26→2026年11月30日 07:09 Core'
        self.report(metrics=[night(self.now - timedelta(days=1), 480)])
        # Reproduce the old saved row, using only a synthetic fixture.
        intervals = [
            (datetime.strptime(a, phone_health.DATE).astimezone(), datetime.strptime(b, phone_health.DATE).astimezone(), k)
            for a, b, k in phone_health.SLEEP_LINE.findall(old + '\n' + today)
        ]
        mixed = phone_health.sleep_totals(intervals)
        self.assertEqual(len(mixed['choices']), 2)
        with life_metrics.database(self.root, write=True) as db:
            life_metrics.upsert(db, life_metrics.prefs(db), 'sleep', str(self.now.date()), 'legacy', self.now,
                                False, mixed, self.now.timestamp())
        self.now += timedelta(minutes=1)
        result = self.report(event='快照 睡眠\n' + old + '\n' + today)
        self.assertFalse(result['items'][0]['complete'])
        row = self.admin('metrics_query', topic='sleep')['rows'][0]
        self.assertEqual(len(row['choices']), 1)
        self.admin('metrics_main', day=row['day'], start=row['choices'][0]['start'], observed_at=row['observed_at'])
        rows = self.admin('metrics_query', topic='sleep', date_from='2026-11-29', date_to='2026-11-30')['rows']
        self.assertEqual([row['seconds'] for row in rows], [24180, 28800])
        self.assertNotIn('choices', rows[0])
        visible = query_history(self.root, dict(topic='睡眠', day='today'))[0]
        self.assertNotIn('2026-11-29', visible)
        self.assertIn('24180', visible)

    def test_legacy_night_wake_counts_and_choice_for_disconnected_sleep(self):
        self.admin('metrics_settings', enabled=['sleep', 'heart', 'steps'], care=True)
        sleep = (
            '快照 睡眠\n2026年11月29日 23:00→2026年11月30日 02:00 Core\n'
            '2026年11月30日 02:00→2026年11月30日 02:05 Awake\n'
            '2026年11月30日 02:05→2026年11月30日 02:08 Awake\n'
            '2026年11月30日 02:08→2026年11月30日 06:00 REM'
        )
        self.report(event=sleep)
        current = self.admin('metrics_query', topic='睡眠')['current']
        self.assertEqual((current['valid'], current['mean_awakenings'], current['mean_awake_seconds']), (1, 1, 480))
        self.now += timedelta(seconds=30)
        mixed = sleep + '\n2026年11月30日 09:00→2026年11月30日 10:00 Core'
        self.report(event=mixed)
        report = self.admin('metrics_query', topic='睡眠')
        self.assertEqual(report['current']['valid'], 0)
        row = report['rows'][0]
        self.assertEqual(len(row['choices']), 2)
        self.admin('care', op='create', nights=1, goal_minutes=420, time='00:00')
        self.admin('metrics_main', day=row['day'], start=row['choices'][0]['start'], observed_at=row['observed_at'])
        self.assertIn('due_items', self.admin('metrics_info')['rule'])
        self.dismiss_current()
        self.now += timedelta(seconds=30)
        self.report(event=mixed)
        report = self.admin('metrics_query', topic='睡眠')
        self.assertNotIn('due_items', self.admin('metrics_info')['rule'])
        self.assertEqual(report['current']['mean_seconds'], (7 * 60 - 8) * 60)
        self.assertEqual(report['rows'][0]['nap_seconds'], 3600)
        self.report(
            event='快照 心率步数\n步数日期：2026年11月29日 23:59\n步数： 5192\n心率时间：2026年11月30日 07:20\n心率： 68'
        )
        # The original combined Shortcut requests one sample, even if that sample is from yesterday.
        snapshot = self.admin('metrics_query', topic='steps')
        self.assertEqual(snapshot['rows'][0]['count'], 5192)
        self.assertEqual(snapshot['current']['valid'], 0)
        heart = self.admin('metrics_query', topic='heart')
        self.assertEqual(heart['rows'][0]['latest'], 68)
        self.assertFalse(heart['current']['valid'])

    def test_structured_sleep_requires_source_bound_choice_and_preserves_it_on_replay(self):
        self.admin('metrics_settings', enabled=['sleep', 'heart'])
        self.now = self.now.replace(hour=14)

        def at(hours):
            return (self.now - timedelta(hours=hours)).isoformat()

        value = dict(
            stages=[
                dict(start=at(2), end=at(1), stage='Deep'),
                dict(start=at(15), end=at(1), stage='In Bed'),
                dict(start=at(15), end=at(8), stage='Core'),
            ],
            samples=[dict(at=at(12), bpm=63), dict(at=at(1.5), bpm=89)],
        )
        item = night(self.now, 0, value=value)
        self.assertFalse(self.report(metrics=[item])['items'][0]['complete'])
        page = self.admin('metrics_query', topic='睡眠')
        self.assertEqual(page['current']['valid'], 0)
        row = page['rows'][0]
        self.assertEqual([v['seconds'] for v in row['choices']], [25200, 3600])
        self.admin(
            'metrics_main',
            day=row['day'],
            source=row['sources'][0],
            start=row['choices'][0]['start'],
            observed_at=row['observed_at'],
        )
        self.assertEqual(self.report(metrics=[item])['items'][0]['status'], 'duplicate')
        confirmed = self.admin('metrics_query', topic='睡眠')['rows'][0]
        self.assertEqual((confirmed['seconds'], confirmed['nap_seconds'], confirmed['end']), (25200, 3600, at(8)))
        self.assertEqual(confirmed['sleep_hr']['max'], 63)
        detail = self.admin('metrics_query', topic='睡眠', date_from=row['day'], date_to=row['day'])['rows'][0]
        self.assertEqual(detail['segments'], [[at(15), at(8), 'Core']])
        answer = query_history(self.root, dict(view='summary', topic='睡眠'))[0]
        self.assertEqual(json.loads(answer.splitlines()[2])['current']['mean_seconds'], 25200)

    def test_partial_source_never_displaces_a_complete_day(self):
        self.admin('metrics_settings', enabled=['steps'])
        self.report(
            event='快照 步数 日结来源：band1；采集时间：2026年11月30日 10:00；步数日期：2026年11月29日 00:00；步数： 100'
        )
        candidate = self.daily('steps', '2026-11-29', 20, source='phone', complete=False)
        self.report(metrics=[candidate])
        result = self.admin('metrics_query', topic='steps')
        self.assertEqual(result['current']['total'], 100)
        self.assertCountEqual(result['rows'][0]['available_sources'], ['band1', 'phone'])
        text = query_history(self.root, dict(view='summary', topic='步数'))[0]
        self.assertEqual(json.loads(text.splitlines()[2])['current']['total'], 100)
        self.report(
            metrics=[
                dict(candidate, deleted=True, value=None, observed_at=(self.now + timedelta(seconds=1)).isoformat())
            ]
        )
        self.assertEqual(self.admin('metrics_query', topic='steps')['current']['total'], 100)
        self.report(metrics=[dict(candidate, source='watch', complete=True, value=80), dict(candidate, source='band')])
        self.admin('metrics_settings', metric='steps', day=candidate['day'], source='watch')
        self.assertEqual(self.admin('metrics_query', topic='steps')['current']['total'], 80)
        older = '2026-11-28'
        self.report(metrics=[dict(candidate, day=older)])
        self.report(
            event='快照 步数 日结来源：band1；采集时间：2026年11月30日 10:00；步数日期：2026年11月28日 00:00；步数： 150'
        )
        self.assertEqual(
            self.admin('metrics_query', topic='steps', date_from=older, date_to=older)['current']['total'], 150
        )

    def test_old_sleep_replay_cannot_shorten_a_correction_or_rearm_care(self):
        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', goal_minutes=450, nights=1, time='00:00')
        old = '快照 睡眠\n2026年11月29日 23:00→2026年11月30日 06:00 Core'
        corrected = (
            '快照 睡眠\n2026年11月29日 23:00→2026年11月30日 02:00 Core\n'
            '2026年11月30日 02:00→2026年11月30日 03:00 Awake\n'
            '2026年11月30日 03:00→2026年11月30日 07:00 Core'
        )
        for text, seconds, due in (
            (old, 25200, True),
            (old.replace('06:00', '07:00'), 28800, False),
            (old, 28800, False),
            (corrected, 25200, True),
            (old.replace('06:00', '07:00'), 25200, True),
        ):
            self.now += timedelta(minutes=1)
            self.report(event=text)
            self.assertEqual(self.admin('metrics_query', topic='sleep')['current']['mean_seconds'], seconds)
            self.assertEqual('due_items' in self.admin('metrics_info')['rule'], due)

    def test_split_sleep_is_one_decision_and_later_revision_is_visible(self):
        self.admin('metrics_settings', enabled=['sleep'])
        self.now = self.now.replace(hour=14)
        main = '快照 睡眠\n2026年11月29日 23:00→2026年11月30日 06:00 Core'
        self.report(event=main)
        self.now += timedelta(minutes=5)
        self.report(event='快照 睡眠\n2026年11月30日 12:00→2026年11月30日 13:00 Deep')
        report = self.admin('metrics_query', topic='sleep')
        self.assertEqual(report['current']['valid'], 0)
        row = report['rows'][0]
        self.assertEqual([v['seconds'] for v in row['choices']], [25200, 3600])
        self.admin('metrics_main', day=row['day'], start=row['choices'][0]['start'], observed_at=row['observed_at'])
        self.now += timedelta(minutes=5)
        self.report(event=main.replace('06:00', '07:00'))
        row = self.admin('metrics_query', topic='sleep')['rows'][0]
        self.assertEqual(len(row['choices']), 2)
        revised = row['choices'][1]
        self.admin(
            'metrics_main', day=row['day'], start=revised['start'], end=revised['end'], observed_at=row['observed_at']
        )
        detail = self.admin('metrics_query', topic='sleep', date_from=row['day'], date_to=row['day'])
        self.assertEqual(detail['current']['mean_seconds'], 8 * 3600)
        self.assertEqual(detail['rows'][0]['nap_seconds'], 3600)
        self.assertEqual(len(detail['rows'][0]['segments']), 1)
        self.assertNotIn('快照 已记录睡眠', query_history(self.root, dict(topic='睡眠'))[0])
        self.now += timedelta(minutes=5)
        self.report(
            event='快照 睡眠\n2026年11月29日 23:00→2026年11月30日 03:00 Core\n'
            '2026年11月30日 03:00→2026年11月30日 04:00 Awake\n'
            '2026年11月30日 04:00→2026年11月30日 07:00 Core\n'
            '2026年11月30日 12:00→2026年11月30日 13:00 Deep'
        )
        row = self.admin('metrics_query', topic='sleep')['rows'][0]
        self.assertEqual([r['seconds'] for r in row['choices']], [25200, 3600])
        self.admin(
            'metrics_main', day=row['day'], start=revised['start'], end=revised['end'], observed_at=row['observed_at']
        )
        self.assertEqual(self.admin('metrics_query', topic='sleep')['current']['mean_awakenings'], 1)

    def test_replay_after_confirming_an_earlier_wake_day_and_deleting_it(self):
        self.admin('metrics_settings', enabled=['sleep', 'heart'])

        def at(day, hour):
            return self.now.replace(day=day, hour=hour).isoformat()

        stages = [dict(start=at(d, a), end=at(d, b), stage='Core') for d, a, b in [(29, 20, 22), (30, 6, 7)]]
        samples = [dict(at=at(29, 21), bpm=71), dict(at=at(30, 6), bpm=87)]
        row = night(self.now, 0, value=dict(stages=stages, samples=samples))
        self.report(metrics=[row])
        self.admin('metrics_delete', metric='heart', day='2026-11-29')
        choices = self.admin('metrics_query', topic='sleep')['rows'][0]['choices']
        self.assertNotIn('sleep_hr', choices[0])
        self.assertEqual(choices[1]['sleep_hr']['min'], 87)
        self.admin('metrics_main', day=row['day'], observed_at=row['observed_at'], start=at(29, 20), end=at(29, 22))
        self.assertNotIn('sleep_hr', query_history(self.root, dict(topic='睡眠', day='yesterday'))[0])
        self.assertEqual(self.report(metrics=[row])['items'][0]['status'], 'duplicate')
        self.assertEqual(len(self.admin('metrics_query', topic='sleep')['rows']), 1)
        self.admin('metrics_delete', metric='sleep', day='2026-11-29')
        self.report(metrics=[row])
        self.assertNotIn(at(29, 20), query_history(self.root, dict(topic='睡眠', day='today'))[0])

    def test_invalid_short_term_history_does_not_block_setup_or_recovery(self):
        self.report(event='快照 心率步数\n步数日期：2026年11月29日 23:59\n步数：暂无数据')
        self.assertEqual(
            self.client.request(self.port, '/api/mobile/activity', dict(action='metrics_settings', enabled=['bad']))[0],
            400,
        )
        self.admin('list')
        self.admin('metrics_settings', enabled=['sleep'])
        self.report(event='打开 测试')
        self.admin('metrics_delete', metric='steps')
        self.assertNotIn('暂无数据', query_history(self.root, dict(topic='心率步数', day='today'))[0])

    def test_shortcut_day_groups_require_a_checked_source_and_complete_calendar_days(self):
        self.admin('metrics_settings', enabled=['steps', 'heart'])
        title = '快照 心率步数\n'
        values = (
            '步数日期：2026年11月30日 00:00\n2026年11月29日 00:00\n2026年11月28日 00:00\n'
            '2026年11月27日 00:00\n2026年11月26日 00:00\n步数： 23\n2,100\n1200\n900\n56\n'
            '心率时间：2026年11月30日 10:20\n心率： 76'
        )
        self.report(event=title + values)
        self.assertEqual(self.admin('metrics_query', topic='steps')['current']['valid'], 0)
        source = '日结来源：watch\n采集时间：2026年11月30日 11:50\n'
        event = title + values + '\n' + source.rstrip()
        self.admin('metrics_settings', enabled=['heart'])
        self.report(event=event)
        self.admin('metrics_settings', enabled=['steps', 'heart'])
        self.assertTrue(all(r['status'] == 'duplicate' for r in self.report(event=event)['items']))
        result = self.admin('metrics_query', topic='steps')
        self.assertEqual((result['current']['valid'], result['current']['total']), (3, 4200))
        self.assertEqual(result['sync']['last_complete'], '2026-11-29')
        answer = json.loads(query_history(self.root, dict(view='summary', topic='heart'))[0].splitlines()[2])
        self.assertEqual(answer['current']['last_sample']['bpm'], 76)
        self.assertIn('10:20', answer['current']['last_sample']['measured_at'])
        self.assertEqual(answer['current']['valid'], 0)
        self.report(400, event=event.replace('1200\n', ''))
        self.report(event=event.replace('11:50', '11:30').replace('1200', '20'))
        result = self.admin('metrics_query', topic='steps')
        self.assertEqual(result['current']['total'], 4200)
        self.assertTrue(result['sync']['error'])

    def test_day_close_recovers_offline_days_and_keeps_failed_progress(self):
        self.admin('metrics_settings', enabled=['steps', 'heart'])
        for _ in range(14):
            stamp = f'{self.now:%Y}年{self.now:%m}月{self.now:%d}日 {self.now:%H:%M}'
            self.report(event=f'快照 心率步数\n步数日期：{stamp}\n步数： 300\n心率时间：{stamp}\n心率： 74')
            self.now += timedelta(days=1)
        self.assertEqual(self.admin('metrics_query', topic='steps', period='30d')['current']['valid'], 0)
        request = dict(metric='steps', source='apple_health')
        dates = self.report(sync=request)['dates']
        self.assertEqual(len(dates), 14)

        def close(days):
            return [self.daily('steps', day, 2345) for day in days]

        self.report(metrics=close(dates[:3]))
        self.report(400, metrics=close(dates[3:6]) + [dict(close(dates[6:7])[0], value=-1)])
        self.assertIn(dates[3], self.report(sync=request)['dates'])
        self.now += timedelta(days=2)
        self.report(metrics=close(self.report(sync=request)['dates']))
        result = self.admin('metrics_query', topic='steps', period='30d')
        self.assertEqual(result['current']['valid'], 16)
        self.assertEqual(result['current']['mean'], 2345)
        stamp = self.admin('metrics_query', topic='steps')['sync']['accepted_at']
        self.report(400, metrics=[dict(close(dates[:1])[0], value=-1)])
        self.now += timedelta(hours=1)
        self.report(metrics=[dict(close(dates[:1])[0], observed_at=(self.now - timedelta(days=3)).isoformat())])
        sync = self.admin('metrics_query', topic='steps')['sync']
        self.assertEqual(sync['accepted_at'], stamp)
        self.assertTrue(sync['error'])
        self.now += timedelta(days=24)
        gaps = self.report(sync=dict(metric='heart', source='apple_health'))['dates']
        self.assertEqual(len(gaps), 40)
        self.assertIn('2026-12-29', gaps)
        self.report(metrics=[self.daily('heart', gaps[-1], dict(min=52, max=121, count=817))])
        detail = self.admin('snapshot', day='yesterday', topic='心率')['detail']
        self.assertIn('52–121 次/分', detail)
        self.assertNotIn('817', detail)

    def test_daily_sleep_keeps_revisions_pending_and_ignores_conflicts_on_other_days(self):
        self.admin('metrics_settings', enabled=['sleep'], care=True)
        self.admin('care', op='create', nights=1, goal_minutes=450, time='00:00')
        self.now = self.now.replace(hour=15)
        header = '2026年11月29日 01:00→2026年11月29日 03:00 Core\n2026年11月29日 02:00→2026年11月29日 03:00 Deep\n'
        main = '2026年11月29日 23:00→2026年11月30日 07:00 Core'

        def send(value):
            self.now += timedelta(hours=1)
            job = self.report(sync=dict(metric='daily', source='watch'))['jobs'][0]
            self.report(metrics=dict(job['row'], value=header + value))
            return self.admin('metrics_query', topic='sleep')['rows'][0]

        row = send(main + '\n2026年11月30日 12:00→2026年11月30日 13:00 Deep')
        self.admin('metrics_main', day=row['day'], start=row['choices'][0]['start'], observed_at=row['observed_at'])
        for _ in range(2):
            row = send(main.replace('07:00', '06:00'))
            self.assertFalse(row['complete'])
            self.assertEqual(row['nap_seconds'], 3600)
            self.assertNotIn('due_items', self.admin('metrics_info')['rule'])

    def test_historical_pulse_does_not_use_upload_time_as_measurement(self):
        self.admin('metrics_settings', enabled=['heart'])
        stamp = (self.now - timedelta(days=2)).isoformat()
        row = self.daily('heart', stamp[:10], dict(latest=75, min=60, max=110), source='band')
        self.report(metrics=row)
        self.assertIsNone(self.admin('metrics_query', topic='heart')['current']['last_sample']['measured_at'])
        self.report(400, metrics=dict(row, value=dict(latest=75, measured_at=self.now.isoformat())))
        self.now += timedelta(minutes=1)
        self.report(metrics=dict(row, observed_at=self.now.isoformat(), value=dict(row['value'], measured_at=stamp)))
        self.assertEqual(self.admin('metrics_query', topic='heart')['current']['last_sample']['measured_at'], stamp)

    def test_daily_heart_range_keeps_last_measurement(self):
        self.admin('metrics_settings', enabled=['heart'])
        self.report(
            event='快照 心率步数\n日结来源：watch\n采集时间：2026年11月30日 11:40\n心率时间：2026年11月30日 11:20\n心率：72'
        )
        self.now += timedelta(days=1)
        job = self.report(sync=dict(metric='daily', source='watch'))['jobs'][0]
        self.report(metrics=dict(job['row'], value=dict(min=60, max=112)))
        summary = self.admin('metrics_query', topic='heart')['current']
        self.assertEqual((summary['min'], summary['max'], summary['last_sample']['bpm']), (60, 112, 72))
        self.assertIn('11:20', summary['last_sample']['measured_at'])

    def test_daily_jobs_rotate_permanent_gaps_without_losing_recent_or_restored_days(self):
        self.admin('metrics_settings', enabled=['steps'])
        date = '2026-11-10'
        self.report(metrics=self.daily('steps', date, 1234, source='watch'))
        self.admin('metrics_delete', metric='steps', day=date)
        self.admin('metrics_restore', metric='steps', day=date)
        self.now += timedelta(days=365)
        seen = set()
        for _ in range(13):
            jobs = self.report(sync=dict(metric='daily', source='watch'))['jobs']
            self.assertLessEqual(len(jobs), 32)
            self.assertEqual(jobs[0]['row']['day'], str(self.now.date() - timedelta(days=1)))
            seen.update(job['row']['day'] for job in jobs)
        self.assertEqual(len(seen), 366)
        self.assertIn(date, seen)
        self.assertNotIn('2026-11-11', seen)

    def test_daily_shortcut_resumes_all_metrics_after_ten_offline_days(self):
        self.admin('metrics_settings', enabled=['sleep', 'heart', 'steps'], care=True)
        self.admin('care', op='create', nights=3, goal_minutes=420, time='09:00')
        self.now += timedelta(days=10)
        request = dict(metric='daily', source='huawei')

        def jobs():
            return self.report(sync=request)['jobs']

        def day_label(t):
            return f'{t:%Y}年{t:%m}月{t:%d}日'

        def fill(job):
            row = job['row']
            d = datetime.fromisoformat(row['day'])
            self.assertLessEqual(datetime.fromisoformat(job['end']), self.now)
            self.assertNotIn('value', row)
            if row['metric'] == 'sleep':
                spans = [
                    f'{day_label(t - timedelta(days=1))} 23:00→{day_label(t)} 05:00 Core'
                    for t in (d - timedelta(days=1), d, d + timedelta(days=1))
                    if t.date() <= self.now.date()
                ]
                value = '\n'.join(spans)
            else:
                value = 2345 if row['metric'] == 'steps' else dict(min=58, max=112)
            return dict(row, value=value)

        first = jobs()
        self.assertEqual(len(first), 31)
        only_yesterday = '2026年12月9日 02:30→2026年12月9日 08:00 Deep'
        self.assertEqual(
            self.report(metrics=dict(first[0]['row'], value=only_yesterday))['items'][0]['status'], 'missing'
        )
        self.assertIsNone(self.admin('metrics_query', topic='sleep')['sync']['accepted_at'])
        self.report(event='快照 睡眠\n2026年12月9日 23:00→2026年12月10日 05:00 Core')
        for job in first[:14]:
            self.report(metrics=fill(job))
        self.report(400, metrics=dict(first[14]['row'], value=-1))
        self.now += timedelta(hours=1)
        retry = jobs()
        self.assertLess(len(retry), len(first))
        self.assertIn(first[14]['row']['day'], [j['row']['day'] for j in retry])
        for job in retry:
            self.report(metrics=fill(job))
        self.assertEqual(len(jobs()), 10)
        for topic, count in [('sleep', 11), ('heart', 10), ('steps', 10)]:
            page = self.admin('metrics_query', topic=topic, period='30d')['current']
            chat = query_history(self.root, dict(view='summary', topic=topic, period='30d'))[0]
            self.assertEqual(page, json.loads(chat.splitlines()[2])['current'])
            self.assertEqual(page['valid'], count)
        ref = self.admin('metrics_info')['rule']['due_items'][0]['ref']
        self.now += timedelta(minutes=20)
        for job in jobs():
            self.report(metrics=fill(job))
        self.assertEqual(ref, self.admin('metrics_info')['rule']['due_items'][0]['ref'])
        self.admin('metrics_delete', metric='sleep', day=str(self.now.date()))
        self.assertNotIn(str(self.now.date()), [j['row']['day'] for j in jobs()])
        self.admin('metrics_settings', paused=True)
        self.report(400, sync=request)

    def test_live_heart_subscribes_only_to_the_confirmed_band_and_disconnects(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from veil.life import watch_pulse

        calls = []
        packet = bytes([6, 87])

        class Client:
            def __init__(self, device, *, pair, services, disconnected_callback):
                calls.append((device.address, pair, services))
                self.disconnect = disconnected_callback

            async def __aenter__(self):
                return self

            async def start_notify(self, characteristic, notify):
                calls.append(characteristic)
                notify(None, bytes([4, 91]))
                notify(None, bytes([7, 255, 255]))
                if packet:
                    notify(None, packet)
                else:
                    self.disconnect(self)

            async def __aexit__(self, *_):
                calls.append('closed')
                self.disconnect(self)

        def found(address):
            return (SimpleNamespace(address=address, name='HUAWEI Band'), SimpleNamespace(local_name=None))

        scan = AsyncMock(return_value={'one': found('one')})
        ble = SimpleNamespace(BleakScanner=SimpleNamespace(discover=scan), BleakClient=Client)
        live = dict(view='live')
        with patch.dict('sys.modules', {'bleak': ble, 'bleak.exc': SimpleNamespace(BleakError=ConnectionError)}):
            self.assertEqual(
                self.client.request(self.port, '/api/mobile/activity', {'action': 'pulse_scan'}, key=self.key)[0], 403
            )
            self.report(400, action='pulse_scan')
            query_history(self.root, {})
            scan.assert_not_awaited()
            candidate = self.admin('pulse_scan')
            self.assertFalse(calls)
            self.admin('pulse_on', **candidate)
            scan.return_value = {'other': found('other')}
            self.assertIn('广播', query_history(self.root, live)[0])
            self.assertFalse(calls)
            scan.return_value['one'] = found('one')
            self.assertEqual(self.client.request(self.port, '/api/mobile/activity', {'action': 'pulse_scan'})[0], 400)
            self.assertIn('"bpm": 87', query_history(self.root, live)[0])
            self.assertEqual(calls, [('one', False, [watch_pulse.SERVICE]), watch_pulse.MEASUREMENT, 'closed'])
            packet = None
            result, state, _ = query_history(self.root, live)
            self.assertEqual(state, '出错')
            self.assertNotIn('87', result)
            self.assertEqual(calls.count('closed'), 2)
            self.admin('pair')
            self.assertEqual(query_history(self.root, live)[1], '被拒绝')

    def test_live_heart_uses_only_new_samples_and_honors_revocation(self):
        from veil.life import watch_pulse

        self.assertEqual(watch_pulse._bpm(bytes([6, 74])), 74)
        self.assertEqual(watch_pulse._bpm(bytes([1, 1, 1])), 257)
        self.assertIsNone(watch_pulse._bpm(bytes([4, 82])))
        self.assertIsNone(watch_pulse._bpm(bytes([1, 82])))
        self.admin('metrics_settings', enabled=['heart'])
        self.report(event='快照 心率 心率时间：2026年11月30日 10:10；心率：62')
        live = dict(view='live', topic='心率')
        with patch.object(watch_pulse, 'read', return_value=dict(target='watch-id', name='HUAWEI Band 9')) as read:
            self.assertEqual(query_history(self.root, live)[1], '被拒绝')
            read.assert_not_called()
            detected = self.admin('pulse_scan')
            self.admin('pulse_off')
            self.assertEqual(
                self.client.request(self.port, '/api/mobile/activity', dict(action='pulse_on', **detected))[0], 400
            )
            self.assertTrue(self.admin('pulse_on', **self.admin('pulse_scan'))['pulse'])
            read.return_value = dict(bpm=81, received_at=self.now.isoformat())
            result, state, _ = query_history(self.root, live)
            self.assertEqual(state, '成功')
            self.assertIn('"bpm": 81', result)
            self.assertEqual(read.call_args.args[0], 'watch-id')
            self.assertNotIn('watch-id', str(self.admin('list')))
            self.assertEqual(self.admin('metrics_query', topic='heart')['current']['last_sample']['bpm'], 62)
            read.side_effect = ValueError('未收到广播')
            result, state, _ = query_history(self.root, live)
            self.assertEqual(state, '出错')
            self.assertNotIn('62', result)
            self.admin('metrics_settings', paused=True)
            self.assertEqual(query_history(self.root, live)[1], '被拒绝')
            self.admin('metrics_settings', paused=False)

            def revoke(_, check):
                self.admin('metrics_settings', paused=True)
                self.admin('metrics_settings', paused=False)
                return dict(bpm=82)

            read.side_effect = revoke
            result, state, _ = query_history(self.root, live)
            self.assertEqual(state, '被拒绝')
            self.assertNotIn('82', result)

    def test_failed_delete_keeps_both_views_consistent(self):
        self.admin('metrics_settings', enabled=['sleep'])
        self.report(event='快照 睡眠\n2026年11月29日 23:00→2026年11月30日 06:00 Core')
        request = dict(action='metrics_delete', metric='sleep', day='2026-11-30')
        with patch('veil.phone_activity._save', side_effect=OSError('simulated failure')):
            self.assertEqual(self.client.request(self.port, '/api/mobile/activity', request)[0], 500)
        self.assertEqual(self.client.request(self.port, '/api/mobile/activity', dict(request, day=None))[0], 400)
        maintain(self.root)
        self.assertEqual(self.admin('metrics_query', topic='sleep')['current']['valid'], 1)
        self.assertIn('25200', query_history(self.root, dict(topic='睡眠', day='today'))[0])
        self.admin(**request)
        maintain(self.root)
        self.assertNotIn('25200', query_history(self.root, dict(topic='睡眠', day='today'))[0])

    def test_pause_and_partial_delete_do_not_join_or_block_other_metrics(self):
        self.admin('metrics_settings', enabled=['steps', 'heart', 'usage'], apps=True)
        self.report(event='打开 阅读')
        self.now += timedelta(minutes=5)
        self.admin('metrics_settings', paused=True)
        self.now += timedelta(hours=3)
        self.admin('metrics_settings', paused=False)
        self.now += timedelta(minutes=5)
        self.report(event='离开 阅读')
        self.assertLessEqual((self.admin('stats')['stats']['apps'][0]['seconds'] or 0), 600)
        event = '快照 心率步数\n步数日期：2026年11月30日 12:30\n步数： 1234\n心率时间：2026年11月30日 12:25\n心率： 78'
        self.report(event=event.replace('1234', '1111'))
        self.admin('metrics_delete', metric='heart')
        self.now += timedelta(minutes=3)
        result = self.report(event=event)
        self.assertEqual([r['status'] for r in result['items']], ['updated', 'excluded'])
        self.assertEqual(self.admin('metrics_query', topic='steps')['rows'][0]['count'], 1234)
        detail = self.admin('snapshot', day='today', topic='心率步数')['detail']
        self.assertIn('1234', detail)
        self.assertNotIn('78', detail)
        self.assertFalse(self.admin('metrics_query', topic='heart')['rows'])

    def test_old_step_sample_cannot_replace_newer_and_no_reparsing(self):
        from veil.life import phone_health

        self.admin('metrics_settings', enabled=['steps', 'sleep'])
        self.report(event='快照 步数 步数日期：2026年11月29日 23:45；步数： 2100')
        self.now += timedelta(minutes=10)
        self.report(event='快照 步数 步数日期：2026年11月29日 16:00；步数： 200')
        step = self.admin('metrics_query', topic='steps')
        self.assertEqual(step['rows'][0]['count'], 2100)
        self.assertEqual(step['current']['valid'], 0)
        with patch.object(phone_health, 'text_sleep', wraps=phone_health.text_sleep) as reads:
            self.report(
                event='快照 睡眠\n2026年11月29日 23:00→2026年11月30日 06:00 Core\n睡眠心率样本\n2026年11月30日 03:30|65'
            )
            self.assertEqual(reads.call_count, 1)
            reads.reset_mock()
            self.report(event='快照 位置天气 示例天气')
            self.admin('metrics_settings', apps=True)
            self.assertIn('25200', query_history(self.root, dict(topic='睡眠'))[0])
            self.assertEqual(reads.call_count, 0)

    def test_more_awakenings_are_visible_even_when_sleep_time_is_unchanged(self):
        from veil.life import life_care

        self.admin('metrics_settings', enabled=['sleep'], care=True)
        rows = []
        for i in range(14):
            at = self.now - timedelta(days=i, hours=4)
            intervals = []
            for start, end, stage in (
                [(-430, -220, 'Core'), (-220, -210, 'Awake'), (-210, 0, 'REM')] if i < 7 else [(-420, -210, 'Deep'), (-210, 0, 'Core')]
            ):
                intervals.append(
                    dict(
                        start=(at + timedelta(minutes=start)).isoformat(),
                        end=(at + timedelta(minutes=end)).isoformat(),
                        stage=stage,
                    )
                )
            rows.append(night(at, 0, value=dict(stages=intervals)))
        self.report(metrics=rows)
        self.assertIn('Sleep log updated', life_care.wake_hint(self.root, self.now))
        summary = self.admin('metrics_query', topic='sleep')
        self.assertEqual(summary['current']['mean_seconds'], summary['previous']['mean_seconds'])
        self.assertEqual((summary['current']['mean_awakenings'], summary['previous']['mean_awakenings']), (1, 0))
        self.report(metrics=[night(self.now, 420)])
        current = self.admin('metrics_query', topic='sleep')['current']
        self.assertEqual((current['valid'], current['awakening_nights'], current['mean_awakenings']), (7, 6, 1))


class CareFlowTests(unittest.TestCase):
    def setUp(self):
        from dataclasses import replace
        from unittest.mock import Mock

        from tests import test_autonomy
        from veil.autonomy.autonomy import AutonomyController
        from veil.core.veil_agent import Chat
        from veil.phone_activity import activity

        f = test_autonomy.AutonomyTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        cfg = replace(
            f.cfg, tools={'enabled': True, 'max_steps': 6}, provider={**f.cfg.provider, 'max_input_tokens': 65536}
        )
        f.activity.set(True)
        self.hub = f.hub
        self.chat = self.hub.chat = Chat(
            cfg, f.store, f.budget, Mock(), tools=test_autonomy._directory(), output=f.hub.output
        )
        self.controller = self.hub.autonomy = AutonomyController(self.chat, self.hub)
        self.controller.set_quiet_enabled(False)
        self.root = f.store.root / cfg.id
        self.now = datetime.now().astimezone()
        self.key = activity(self.root, 'pair', device='fixture')['key']
        activity(
            self.root,
            'metrics_settings',
            device='fixture',
            body=dict(action='metrics_settings', enabled=['sleep'], care=True),
        )

    def upload(self, rows):
        from veil.phone_activity import activity

        return activity(self.root, 'report', device='fixture', key=self.key, body={'metrics': rows})

    def test_sleep_update_waits_for_delivery_and_does_not_judge_or_repeat(self):
        from tests.chat_fixture import _text_message
        from veil.autonomy.autonomy import AutonomyController
        from veil.core.agent_types import RequestNotSent

        first = night(self.now - timedelta(seconds=4), 240)
        self.upload([first])
        cue = 'Sleep log updated'
        self.assertIn(cue, self.controller._context().text)
        self.chat.model.side_effect = RequestNotSent('synthetic outage')
        self.controller.run()
        self.hub.autonomy = self.controller = AutonomyController(self.chat, self.hub)
        self.chat.model.side_effect = None
        self.chat.model.return_value = (_text_message('Quiet.'), 10, 2, 0)
        self.controller.run()
        visible = str(self.chat.model.call_args.args[0])
        self.assertIn(cue, visible)
        self.assertIn('240 min (1/7), prior 7: no data', visible)
        for file in self.root.glob('request-snapshots/**/*.json'):
            self.assertNotIn('240 min', file.read_text(encoding='utf8'))
        self.assertNotIn('"seconds": 14400', visible)
        self.upload([dict(first, observed_at=(self.now - timedelta(seconds=2)).isoformat())])
        self.assertNotIn(cue, self.controller._context().text)
        self.upload([night(self.now, 241)])
        self.assertIn(cue, self.controller._context().text)

    def test_snoozed_commitment_does_not_hide_new_sleep(self):
        from veil.life import life_care

        tomorrow = self.now + timedelta(days=1)
        life_care.manage(
            self.root, dict(action='followup', followup_status='snoozed', snoozed_until=tomorrow.isoformat()), self.now
        )
        self.upload([night(self.now - timedelta(days=i), 420 if i else 240) for i in range(14)])
        hint = life_care.wake_hint(self.root, self.now)
        self.assertIn('Sleep log updated', hint)
        self.assertIn(tomorrow.isoformat(), hint)
        self.assertIn('240 min. 7 days', hint)
        self.assertIn('394 min (7/7), prior 7: 420 min (7/7)', hint)
        self.assertNotIn('care_ref=', hint)

    def test_yesterday_is_the_same_anchor_for_wake_rule_and_tool(self):
        from veil.life import life_care
        from veil.phone_activity import query_history

        life_care.manage(self.root, dict(action='create', nights=3, goal_minutes=450), self.now - timedelta(days=16))
        self.upload([night(self.now - timedelta(days=i), 180 if i == 7 else 420) for i in range(1, 15)])
        result = json.loads(
            query_history(self.root, dict(view='summary', topic='睡眠', period='7d'))[0].splitlines()[2]
        )
        self.assertLess(result['current']['mean_seconds'], result['previous']['mean_seconds'])
        self.assertEqual(result['current']['end'], str(self.now.date() - timedelta(days=1)))
        self.assertEqual(life_care.info(self.root, self.now)['rule']['streak'], 14)

    def queue_reminder(self):
        import re

        from veil.chat.bubbles import send_message
        from veil.life import life_care

        life_care.manage(self.root, dict(action='create', nights=1, goal_minutes=420, time='00:00'), self.now)
        self.upload([night(self.now - timedelta(seconds=5), 240)])
        self.hub.input_coordinator.set_composing(True)

        def compose(context, **kwargs):
            self.chat.turn.autonomy = True
            self.ref = re.search(r'care_ref=([a-f0-9]+)', context)[1]
            result = send_message(self.chat, dict(text='Four hours', care_ref=self.ref), 'request', 'call')
            self.assertEqual(result[1], '已暂缓')
            return 'Queued'

        self.chat.send = compose
        self.controller.run()

    def release_obsolete_draft(self):
        from veil.life import life_care

        self.hub.input_coordinator.set_composing(False)
        self.hub._flush_autonomy_messages()
        self.assertNotIn('Four hours', str(self.chat.store.read(self.chat.path)))
        return life_care.info(self.root, self.now)['rule']

    def test_pending_message_changes_version_before_release(self):
        self.queue_reminder()
        self.upload([night(self.now - timedelta(seconds=5), 360, observed_at=self.now.isoformat())])
        self.assertNotEqual(self.release_obsolete_draft()['due_items'][0]['ref'], self.ref)

    def test_repair_invalidates_queued_draft_but_keeps_agreement(self):
        from veil.phone_activity import activity

        self.queue_reminder()
        activity(self.root, 'pair', device='fixture')
        self.assertNotEqual(self.release_obsolete_draft()['due_items'][0]['ref'], self.ref)

    def test_queued_reminder_rechecked_after_correction(self):
        self.queue_reminder()
        self.upload([night(self.now, 480)])
        rule = self.release_obsolete_draft()
        self.assertNotIn('due_items', rule)
        self.assertNotIn('last', rule)

    def test_owner_agreement_due_wake_receipt_and_no_duplicate(self):
        import re

        from tests.chat_fixture import _text_message, _tool_message
        from veil.life import life_care

        def model(messages, **kwargs):
            tools = {t['function']['name']: t['function'] for t in kwargs.get('tools') or []}
            text = '\n'.join(str(m.get('content')) for m in messages)
            if self.chat.model.call_count == 1:
                self.assertIn('goal_minutes', str(tools['life_record']))
                reply = _tool_message(
                    (
                        'rule',
                        'life_record',
                        dict(kind='care', action='create', goal_minutes=420, nights=1, time='00:00'),
                    )
                )
            elif self.chat.model.call_count == 2:
                self.assertIn('goal_minutes', text)
                reply = _text_message('I will.')
            elif self.chat.model.call_count == 3:
                self.assertIn('Sleep commitment due', text)
                self.assertIn('summary', str(tools['check_phone']))
                reply = _tool_message(('check', 'check_phone', dict(view='summary', topic='睡眠', period='7d')))
            elif self.chat.model.call_count == 4:
                self.assertIn('21600', text)
                self.assertIn('care_ref', str(tools['bubble_up']))
                ref = re.search(r'care_ref=([a-f0-9]+)', text)[1]
                reply = _tool_message(
                    ('send', 'bubble_up', dict(care_ref=ref, text='You asked me to check. Six hours.'))
                )
            else:
                reply = _text_message('Done.')
            return reply, 10, 2, 0

        self.chat.model.side_effect = model
        self.chat.send('Remind me from midnight if one night is under 420 minutes.')
        self.upload([night(self.now, 360)])
        self.controller.run()
        rule = life_care.info(self.root, self.now)['rule']
        rows = [r for r in self.chat.store.read(self.chat.path) if r.get('care_ref')]
        self.assertEqual(len(rows), 1, rule)
        self.assertEqual(rule['last']['message_id'], rows[0]['message_id'])
        self.assertNotIn('commitment due', life_care.wake_hint(self.root, self.now))
        for file in (self.root / 'tools.jsonl', *self.root.glob('request-snapshots/**/*.json')):
            self.assertNotIn('"mean_seconds": 21600', file.read_text(encoding='utf8'))

    def test_restart_after_chat_append_and_push_failure_cannot_redeliver(self):
        from veil.autonomy.autonomy import AutonomyController
        from veil.life import life_care

        past = self.now - timedelta(hours=3)
        life_care.manage(
            self.root,
            dict(
                action='followup', followup_status='snoozed', snoozed_until=(past + timedelta(minutes=10)).isoformat()
            ),
            past,
        )
        context = self.controller._context().text
        import re

        ref = re.search(r'care_ref=([a-f0-9]+)', context)[1]
        self.chat.store.append(
            self.chat.path,
            {
                'role': 'assistant',
                'content': 'A prior reminder',
                'time': past.isoformat(),
                'message_id': 'saved-message',
                'care_ref': ref,
            },
        )
        from veil.life import life_metrics

        with life_metrics.database(self.root, write=True) as db:
            old = life_metrics.get(db, 'care')
            old['pending'] = old.pop('due_items')[0]
            old['pending'].pop('id')
            life_metrics.save(db, 'care', old)
        self.assertNotEqual(life_care.info(self.root, self.now)['rule']['due_items'][0]['ref'], ref)
        self.hub.autonomy = AutonomyController(self.chat, self.hub)
        with patch('veil.autonomy.phone_push.notify') as push:
            self.assertNotIn('care_ref=', self.hub.autonomy._context().text)
            push.assert_not_called()
        rule = life_care.info(self.root, self.now)['rule']
        self.assertEqual(rule['last']['message_id'], 'saved-message')
        self.assertNotIn('due_items', rule)
        ack = dict(action='followup', followup_status='completed', care_id='saved-message')
        life_care.manage(self.root, ack, self.now)
        life_care.manage(self.root, dict(action='create', nights=1, goal_minutes=420, time='00:00'), self.now)
        self.upload([night(self.now, 300)])
        rule = life_care.info(self.root, self.now)['rule']
        self.assertEqual(rule['last']['acknowledged'], self.now.isoformat())
        for item in rule['due_items']:
            skip = dict(action='care', op='followup', followup_status='dismiss', version=item['version'])
            rule = life_care.manage(self.root, skip, self.now + timedelta(minutes=1))
        self.assertEqual(rule['last']['acknowledged'], self.now.isoformat())
        self.assertNotIn('due_items', rule)

    def test_both_obligations_reach_the_model_and_settle_independently(self):
        import re

        from tests.chat_fixture import _text_message, _tool_message
        from veil.life import life_care

        past = self.now - timedelta(minutes=3)
        life_care.manage(self.root, dict(action='create', goal_minutes=420, nights=1, time='00:00'), past)
        life_care.manage(self.root, dict(action='followup', followup_status='scheduled',
                                       snoozed_until=(past + timedelta(minutes=1)).isoformat()), past)
        self.upload([night(self.now, 330)])

        def model(messages, **kwargs):
            text = str(messages)
            results = [m['content'] for m in messages if m['role'] == 'tool']
            if not results:
                self.assertIn('short_sleep', text)
                self.assertIn('review,', text)
                reply = _tool_message(('read', 'check_phone', dict(view='summary', topic='睡眠')))
            elif len(results) == 1:
                ref = json.loads(results[0].splitlines()[2])['care_ref']
                reply = _tool_message(('review', 'bubble_up', dict(text='Reviewed.', care_ref=ref)))
            elif len(results) == 2:
                self.assertIn('message_id=', results[-1])
                ref = re.search(r'care_ref=([a-f0-9]+)', text)[1]
                reply = _tool_message(('short', 'bubble_up', dict(text='Five and a half hours.', care_ref=ref)))
            else:
                reply = _text_message('Done.')
            return reply, 10, 2, 0

        self.chat.model.side_effect = model
        self.controller.run()
        sent = [row for row in self.chat.store.read(self.chat.path) if row.get('care_ref')]
        self.assertEqual(len({r['care_id'] for r in sent}), 2)
        self.assertNotIn('Sleep commitment due', self.controller._context().text)
        self.assertEqual(life_care.info(self.root, self.now)['rule']['last']['message_id'], sent[-1]['message_id'])

    def test_recovery_recognizes_delivered_bubble_after_history_backfill(self):
        from veil.autonomy.autonomy import AutonomyController
        from veil.life import life_care

        self.queue_reminder()
        self.hub.input_coordinator.set_composing(False)
        with patch('veil.life.life_care._receipt', side_effect=OSError('interrupted')):
            self.hub._flush_autonomy_messages()
        self.upload([night(self.now - timedelta(days=11), 440)])
        restarted = AutonomyController(self.chat, self.hub)
        self.assertNotIn('Sleep commitment due', restarted._context().text)
        rule = life_care.info(self.root, self.now)['rule']
        self.assertEqual(rule['last']['ref'], self.ref)
        self.assertEqual(len([r for r in self.chat.store.read(self.chat.path) if r.get('care_ref')]), 1)

    def test_unrelated_bubble_and_stopped_queue_do_not_count_as_delivery(self):
        from veil.chat.bubbles import send_message
        from veil.life import life_care

        life_care.manage(self.root, dict(action='create', nights=1, goal_minutes=420, time='00:00'), self.now)
        self.upload([night(self.now, 360)])

        def compose(*args, **kwargs):
            self.chat.turn.autonomy = True
            ref = life_care.info(self.root, self.now)['rule']['due_items'][0]['ref']
            self.assertEqual(send_message(self.chat, dict(text='Unrelated'), 'req', 'other')[1], '成功')
            self.hub.input_coordinator.set_composing(True)
            self.assertEqual(send_message(self.chat, dict(text='Due', care_ref=ref), 'req', 'due')[1], '已暂缓')
            self.assertTrue(self.chat.outbox.cancel())
            return 'Not sent.'

        self.chat.send = compose
        self.controller.run()
        self.assertIn('due_items', life_care.info(self.root, self.now)['rule'])
        self.assertNotIn('last', life_care.info(self.root, self.now)['rule'])

    def test_unspoken_review_waits_for_a_normal_wake_without_system_reminders(self):
        from tests.chat_fixture import _text_message, _tool_message
        from veil.autonomy.autonomy import AutonomyController
        from veil.life import life_care

        past = self.now - timedelta(hours=3)
        life_care.manage(
            self.root,
            dict(
                action='followup', followup_status='snoozed', snoozed_until=(past + timedelta(minutes=10)).isoformat()
            ),
            past,
        )
        self.upload([night(self.now - timedelta(days=2), 360)])
        self.chat.model.return_value = (_text_message('Quiet.'), 10, 2, 0)
        with patch('veil.autonomy.phone_push.notify') as push:
            self.controller.run()
            self.assertIn('waiting for sleep data', str(self.chat.model.call_args.args[0]))
            rule = life_care.info(self.root, self.now)['rule']
            self.assertIn('due_items', rule)
            self.assertNotIn('last', rule)
            self.upload([night(self.now, 450)])
            restarted = AutonomyController(self.chat, self.hub)
            self.assertIn('Sleep commitment due', restarted._context().text)
            self.assertIn('data available', restarted._context().text)
            push.assert_not_called()
            self.assertNotIn('care_ref=', restarted._context().text)
            self.assertIsNone(life_care.info(self.root, self.now)['rule']['due_items'][0]['ref'])

            def model(messages, **kwargs):
                tools = [m['content'] for m in messages if m['role'] == 'tool']
                query = dict(view='summary', topic='sleep')
                if not tools:
                    reply = _tool_message(('old', 'check_phone', dict(query, period='last_month')))
                elif len(tools) == 1:
                    self.assertNotIn('care_ref', tools[-1])
                    reply = _tool_message(('current', 'check_phone', query))
                elif len(tools) == 2:
                    result = json.loads(tools[-1].splitlines()[2])
                    self.assertGreater(result['current']['valid'], 0)
                    reply = _tool_message(('send', 'bubble_up', dict(text='Reviewed.', care_ref=result['care_ref'])))
                else:
                    reply = _text_message('Done.')
                return reply, 10, 2, 0

            self.chat.model.side_effect = model
            self.hub.autonomy = restarted
            restarted.run()
            self.assertNotIn('review', life_care.info(self.root, self.now)['rule'])
        self.assertFalse(any('生活提醒' in e.get('text', '') for e in self.hub.events))
