"""Fictional Shortcut uploads, phone reads and owner-visible tool results."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests import test_mobile_lan as mobile
from veil.phone_activity import query_history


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
        self.now = datetime(2026, 11, 30, 12, tzinfo=timezone(timedelta(hours=8)))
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

    def test_month_replay_correction_and_late_day_agree_across_both_readers(self):
        values = (
            [348 if day not in (3, 9) else None for day in range(1, 17)]
            + [420] * 7
            + [390, 420, None, 432, 330, 336, 324]
        )
        days = [night(self.now.replace(day=i, hour=7), v) for i, v in enumerate(values, 1) if v is not None]
        self.report(400, metrics=days)
        self.admin('metrics_settings', enabled=['sleep'], care=True)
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
        self.assertEqual(both(period='7d')['valid'], 6)
        self.assertTrue(all(r['status'] == 'duplicate' for r in self.report(metrics=days[-1:] * 20)['items']))
        revised = night(self.now.replace(hour=7), 432, observed_at=self.now.isoformat())
        self.assertEqual(self.report(metrics=[revised, days[-1]])['items'][1]['status'], 'older')
        self.assertEqual(both()['mean_seconds'], 376 * 60)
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
        self.report(400, metrics=days)
        self.admin('disable')
        self.report(403, metrics=days)
        self.assertEqual(query_history(self.root, dict(view='summary', **params))[1], '被拒绝')

    def test_segments_expire_and_raw_samples_never_enter_the_database(self):
        from veil.phone_activity import maintain

        self.admin('metrics_settings', enabled=['sleep'])
        day = '2026-11-30'
        def at(clock):
            return f'{day}T{clock}:00+08:00'
        stages = [dict(start=at(a), end=at(b), stage=kind) for a,b,kind in (
            ('00:50','03:15','In Bed'),('01:00','03:00','Asleep'),('01:00','02:00','Core'),
            ('02:00','02:15','Awake'),('02:15','03:00','Deep'))]
        samples = [dict(at=at(t),bpm=v) for t,v in [('01:01',61),('02:10',123.4567),('02:45',79)]]
        self.report(metrics=[night(self.now,0,value={'stages':stages,'samples':samples,'nap_seconds':600})])
        info=dict(topic='睡眠',date_from=day,date_to=day)
        row=self.admin('metrics_query',**info)['rows'][0]
        self.assertEqual((row['seconds'],row['awake'],row['sleep_hr']['max']),(6300,900,79))
        self.assertEqual(len(row['segments']),5)
        self.assertNotIn(b'123.4567',(self.root/'life-metrics.db').read_bytes())
        self.now+=timedelta(days=8)
        maintain(self.root)
        row=self.admin('metrics_query',**info)['rows'][0]
        self.assertNotIn('segments',row)
        self.assertIn('6300',query_history(self.root,dict(topic='睡眠',day=day))[0])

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
        self.assertNotIn('|123', (self.root / 'phone-activity.json').read_text('utf8'))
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
        self.report(event='打开 新应用')
        data = self.admin('metrics_query', topic='usage', period='30d', app='地图')
        self.assertEqual(data['current']['recorded_seconds'], 720)
        self.assertEqual(data['current']['app']['opens'], 1)
        self.assertNotIn('地图', str(self.admin('list')))
        step = dict(
            metric='steps',
            source='watch',
            observed_at=self.now.isoformat(),
            day='2026-11-30',
            unit='count',
            value=2400,
            complete=True,
        )
        self.report(metrics=[step, dict(step, source='phone', value=2200)])
        self.assertFalse(self.admin('metrics_query', topic='steps', period='30d')['current']['valid'])
        self.admin('metrics_settings', metric='steps', source='watch', day='2026-11-30')
        self.assertEqual(self.admin('metrics_query', topic='steps', period='30d')['current']['total'], 2400)
        self.admin('metrics_settings', paused=True)
        self.report(400, metrics=[step])
        self.report(400, event='打开 暂停')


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

    def test_queued_reminder_rechecked_after_correction(self):
        from veil.chat.delivery import send_message
        from veil.life import life_care

        life_care.manage(self.root, dict(action='create', nights=1, goal_minutes=420, time='00:00'), self.now)
        self.upload([night(self.now - timedelta(seconds=2), 360)])
        self.hub.input_coordinator.set_composing(True)

        def compose(*args, **kwargs):
            self.chat.turn.autonomy = True
            ref = life_care.info(self.root, self.now)['rule']['pending']['ref']
            result = send_message(self.chat, dict(text='Due tonight', care_ref=ref), 'request', 'call')
            self.assertEqual(result[1], '已暂缓')
            return 'Queued.'

        self.chat.send = compose
        self.controller.run()
        self.upload([night(self.now, 480)])
        self.hub.input_coordinator.set_composing(False)
        self.hub._flush_autonomy_messages()
        self.assertNotIn('Due tonight', str(self.chat.store.read(self.chat.path)))
        self.assertNotIn('last', life_care.info(self.root, self.now)['rule'])

    def test_local_fallback_is_durable_and_deferral_does_not_wake_a_model(self):
        from veil.life import life_care

        past = self.now - timedelta(hours=3)
        life_care.manage(
            self.root,
            dict(
                action='followup', followup_status='snoozed', snoozed_until=(past + timedelta(minutes=10)).isoformat()
            ),
            past,
        )
        with patch.object(self.controller, 'in_quiet', return_value=True):
            life_care.poll(self.hub)
        self.assertNotIn('last', life_care.info(self.root, self.now)['rule'])
        self.hub._care_checked = None
        with patch('veil.autonomy.phone_push.notify') as push:
            life_care.poll(self.hub)
            self.hub._care_checked = None
            life_care.poll(self.hub)
            push.assert_called_once()
        self.assertEqual(life_care.info(self.root, self.now)['rule']['last']['via'], 'system')
        self.assertEqual(len([x for x in self.hub.events if '约定复查' in x.get('text', '')]), 1)
        self.chat.model.assert_not_called()
