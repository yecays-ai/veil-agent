"""P2-4: unified recent experience projection, visual glance, cross-day time, travel pack,
budget-constrained multi-batch historical photos, and autonomy cleanup."""
import base64
import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import test_chat
from veil.autonomy.autonomy import AutonomyController, GlanceController
from veil.brain.recent_experiences import (
    begin_glance,
    recent_experience_context,
    record_glance,
    record_screen_message,
)
from veil.core.agent_types import RequestFailed, now
from veil.core.veil_agent import (
    DEEPSEEK_IMAGE_TOKENS,
    DEFAULT_IMAGE_TOKENS,
    ActivityState,
    Chat,
    Store,
    estimate_message_tokens,
    image_tokens_for_provider,
)
from veil.life.life_records import effective
from veil.life.life_state import local_time_label, time_separator
from veil.server.web_agent import Hub
from veil.system import request_snapshots
from veil.windows.windows_observer import (
    WindowsToolResult,
    _is_protected_window,
)

TINY_PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN9sAAAAASUVORK5CYII='
)
TINY_DATA_URI = 'data:image/png;base64,' + base64.b64encode(TINY_PNG).decode('ascii')


class P24TimeAndCrossDayTests(unittest.TestCase):
    def test_cross_midnight_under_one_hour_emits_separator(self):
        from datetime import datetime
        local_tz = datetime.now().astimezone().tzinfo
        before = datetime(2026, 12, 1, 23, 50, tzinfo=local_tz).isoformat()
        after = datetime(2026, 12, 2, 0, 5, tzinfo=local_tz).isoformat()
        sep = time_separator(before, after)
        self.assertIn('next day', sep)
        self.assertIn('2026-12-02', sep)
        self.assertIn('00:05', sep)

    def test_same_day_short_gap_has_no_separator(self):
        from datetime import datetime
        local_tz = datetime.now().astimezone().tzinfo
        before = datetime(2026, 12, 1, 23, 50, tzinfo=local_tz).isoformat()
        after = datetime(2026, 12, 1, 23, 58, tzinfo=local_tz).isoformat()
        self.assertEqual(time_separator(before, after), '')

    def test_local_time_label_distinguishes_today_yesterday_and_utc(self):
        ref = '2026-12-02T19:30:00+08:00'
        self.assertEqual(local_time_label('2026-12-02T09:15:00+08:00', ref), 'today 09:15')
        self.assertEqual(local_time_label('2026-12-01T23:50:00+08:00', ref), 'yesterday 23:50')
        # UTC 2026-12-01T16:10:00Z == 2026-12-02T00:10:00+08:00 (today in +08:00!)
        self.assertEqual(local_time_label('2026-12-01T16:10:00Z', ref), 'today 00:10')
        self.assertEqual(local_time_label('2026-11-28T14:00:00+08:00', ref), '2026-11-28 14:00')

    def test_daily_todo_reset_handles_utc_completed_at(self):
        # Completed at 2026-12-01T17:00:00Z == 2026-12-02 local (+08:00); on 2026-12-02 it stays completed
        # when local timezone is UTC+8, and resets on 2026-12-03.
        from datetime import datetime
        utc_stamp = '2026-12-01T17:00:00Z'
        local_day = datetime.fromisoformat('2026-12-01T17:00:00+00:00').astimezone().date().isoformat()
        row = {'kind': 'note', 'repeat': 'daily', 'state': 'completed', 'completed_at': utc_stamp}
        self.assertEqual(effective(row, today=local_day)['state'], 'completed')
        self.assertEqual(effective(row, today='2026-12-05')['state'], 'active')


    def test_history_rows_carry_one_absolute_minute_per_group(self):
        from veil.chat.request_context import autonomy_message_facts, model_history_messages
        events = [
            {'role': 'user', 'content': '我要睡了', 'time': '2026-12-11T09:13:36+08:00', 'message_id': 'u1'},
            {'role': 'assistant', 'content': '晚安', 'time': '2026-12-11T09:13:54+08:00', 'message_id': 'a1'},
            {'role': 'user', 'content': '再见', 'time': '2026-12-11T09:14:10+08:00', 'message_id': 'u2'},
            {'role': 'system', 'content': 'System notice: settings saved.', 'time': '2026-12-11T18:43:21+08:00',
             'origin': 'system_notice', 'message_id': 'n1'},
            {'role': 'assistant', 'content': 'Hey, baby', 'time': '', 'message_id': 'a2'},
        ]
        contents = [row['content'] for row in model_history_messages(None, events, '[photo]', autonomy_message_facts(events))]
        self.assertEqual(contents[:3], [f'[{local_time_label("2026-12-11T09:13:36+08:00")}] 我要睡了', '晚安',
                                        f'[{local_time_label("2026-12-11T09:14:10+08:00")}] 再见'])
        self.assertTrue(contents[3].startswith('— about 9 hours later'))
        self.assertIn(f'[{local_time_label("2026-12-11T18:43:21+08:00")}] System notice: settings saved.',
                      contents[3])
        self.assertEqual(contents[4], 'Hey, baby')  # old rows without a stored time stay untouched

    def test_photo_history_keeps_the_time_before_the_image(self):
        from veil.chat.request_context import model_history_messages
        content = [{'type': 'text', 'text': 'caption'},
                   {'type': 'image_url', 'image_url': {'url': TINY_DATA_URI}}]
        row = model_history_messages(None, [{'role': 'user', 'content': content,
            'time': '2026-12-11T09:13:00+08:00', 'message_id': 'u1'}], '[photo]', autonomy_facts={})[0]
        self.assertEqual(row['content'][0], {'type': 'text',
                                             'text': f'[{local_time_label("2026-12-11T09:13:00+08:00")}]'})
        self.assertEqual(row['content'][1], {'type': 'text', 'text': 'caption'})
        self.assertEqual(row['content'][2]['type'], 'image_url')

    def test_history_text_does_not_depend_on_request_time(self):
        from veil.chat.request_context import model_history_messages
        events = [{'role': 'user', 'content': '早', 'time': '2026-12-11T09:13:00+08:00', 'message_id': 'u1'},
                  {'role': 'assistant', 'content': '早呀', 'time': '2026-12-11T15:46:00+08:00', 'message_id': 'a1'}]
        first = model_history_messages(None, events, '[photo]', autonomy_facts={})
        self.assertEqual(first, model_history_messages(None, events, '[photo]', autonomy_facts={}))
        self.assertNotIn('today', json.dumps(first, ensure_ascii=False))

    def test_ps_is_written_once_per_wake_with_the_fixed_silence_facts(self):
        from veil.chat.request_context import autonomy_message_facts, model_history_messages
        rows = [
            {'role': 'user', 'content': 'bye', 'time': '2026-12-11T09:13:00+08:00', 'message_id': 'u1'},
            {'role': 'assistant', 'content': 'one', 'time': '2026-12-11T15:46:00+08:00',
             'message_id': 'w1', 'autonomy_run_id': 'run1'},
            {'role': 'assistant', 'content': 'two', 'time': '2026-12-11T15:46:05+08:00',
             'message_id': 'w2', 'autonomy_run_id': 'run1'},
            {'role': 'assistant', 'content': 'three', 'time': '2026-12-11T17:40:00+08:00',
             'message_id': 'w3', 'autonomy_run_id': 'run2'},
        ]
        facts = autonomy_message_facts(rows)
        out = model_history_messages(None, rows, '[photo]', autonomy_facts=facts)
        self.assertIn(f'she had not written since {local_time_label("2026-12-11T09:13:00+08:00")}; '
                      'you had woken and messaged her 1 time since', out[1]['content'])
        self.assertIn('you sent this on your own during an autonomous wake', out[1]['content'])
        self.assertNotIn('p.s.', out[2]['content'])
        self.assertIn('messaged her 2 times since', out[3]['content'])

    def test_ps_does_not_change_when_the_history_window_rolls(self):
        from veil.chat.request_context import autonomy_message_facts, model_history_messages
        rows = [
            {'role': 'user', 'content': 'bye', 'time': '2026-12-11T09:13:00+08:00', 'message_id': 'u1'},
            {'role': 'assistant', 'content': 'one', 'time': '2026-12-11T15:46:00+08:00',
             'message_id': 'w1', 'autonomy_run_id': 'run1'},
            {'role': 'assistant', 'content': 'two', 'time': '2026-12-11T15:46:05+08:00',
             'message_id': 'w2', 'autonomy_run_id': 'run1'},
            {'role': 'assistant', 'content': 'three', 'time': '2026-12-11T17:40:00+08:00',
             'message_id': 'w3', 'autonomy_run_id': 'run2'},
        ]
        facts = autonomy_message_facts(rows)
        def ps_of(content):
            return [line for line in str(content).splitlines() if line.startswith('[p.s.')]

        full = model_history_messages(None, rows, '[photo]', autonomy_facts=facts)
        without_user = model_history_messages(None, rows[1:], '[photo]', autonomy_facts=facts)
        self.assertEqual(ps_of(full[1]['content']), ps_of(without_user[0]['content']))
        without_first_wake = model_history_messages(None, rows[2:], '[photo]', autonomy_facts=facts)
        self.assertNotIn('p.s.', without_first_wake[0]['content'])
        self.assertIn('p.s.', without_first_wake[1]['content'])
        appended = [*rows, {'role': 'user', 'content': 'back', 'time': '2026-12-11T19:00:00+08:00',
                            'message_id': 'u2'}]
        later = model_history_messages(None, appended, '[photo]',
                                       autonomy_facts=autonomy_message_facts(appended))
        self.assertEqual(later[1]['content'], full[1]['content'])


class P24PhotoHistoryAndBudgetTests(unittest.TestCase):
    setUp = test_chat.ChatTests.setUp

    def _add_photo(self, filename, caption, msg_id):
        folder = self.store.root / self.cfg.id / 'media'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / filename).write_bytes(TINY_PNG)
        self.store.append(self.chat.path, {
            'role': 'user', 'content': caption, 'message_id': msg_id, 'request_id': msg_id,
            'media': {'filename': filename, 'mime': 'image/png', 'kind': 'image'},
        })

    def test_model_aware_image_token_reserve(self):
        ds = {'model': 'deepseek-chat', 'base_url': 'https://api.deepseek.com/v1'}
        other = {'model': 'gpt-4o', 'base_url': 'https://api.openai.com/v1'}
        custom = {'model': 'custom-vl', 'image_tokens': 2048}
        self.assertEqual(image_tokens_for_provider(ds), DEEPSEEK_IMAGE_TOKENS)
        self.assertEqual(image_tokens_for_provider(other), DEFAULT_IMAGE_TOKENS)
        self.assertEqual(image_tokens_for_provider(custom), 2048)

        img_msg = [{'role': 'user', 'content': [
            {'type': 'text', 'text': 'hi'},
            {'type': 'image_url', 'image_url': {'url': TINY_DATA_URI}},
        ]}]
        ds_est = estimate_message_tokens(img_msg, 0.4, image_tokens=image_tokens_for_provider(ds))
        other_est = estimate_message_tokens(img_msg, 0.4, image_tokens=image_tokens_for_provider(other))
        self.assertLess(ds_est, other_est)
        self.assertGreaterEqual(other_est - ds_est, DEFAULT_IMAGE_TOKENS - DEEPSEEK_IMAGE_TOKENS - 5)

    def test_multiple_photo_batches_survive_many_turns_and_restart_with_order(self):
        # Batch A: 2 photos with distinct captions
        self._add_photo('batch-a1.png', 'batch A first photo', 'a1')
        self._add_photo('batch-a2.png', 'batch A second photo', 'a2')
        self.store.append(self.chat.path, {'role': 'assistant', 'content': 'saw batch A', 'message_id': 'r1'})
        # 4 intermediate text turns (exceeds old HISTORY_PHOTO_TURNS = 3)
        for i in range(4):
            self.store.append(self.chat.path, {'role': 'user', 'content': f'text turn {i}', 'message_id': f'u{i}'})
            self.store.append(self.chat.path, {'role': 'assistant', 'content': f'reply {i}', 'message_id': f'ar{i}'})
        # Batch B: 1 new photo
        self._add_photo('batch-b1.png', 'batch B new photo', 'b1')
        self.store.append(self.chat.path, {'role': 'assistant', 'content': 'saw batch B', 'message_id': 'r2'})

        wide = replace(self.cfg, provider={**self.cfg.provider, 'model': 'deepseek-chat', 'max_input_tokens': 60000})
        model = Mock(return_value=('Comparing batch A and batch B.', 200, 30, 0))
        reopened = Chat(wide, Store(self.store.root), self.budget, model)
        reopened.send('compare batch A first photo with batch B')

        sent = model.call_args.args[0]
        photo_captions = []
        for msg in sent[:-1]:
            if msg.get('role') == 'user' and isinstance(msg.get('content'), list):
                has_img = any(p.get('type') == 'image_url' for p in msg['content'])
                texts = [p.get('text', '') for p in msg['content'] if p.get('type') == 'text']
                if has_img:
                    photo_captions.append(test_chat.without_time(' '.join(texts)).strip())
        self.assertEqual(photo_captions, ['batch A first photo', 'batch A second photo', 'batch B new photo'])

    def test_tight_budget_degrades_oldest_photo_before_dropping_text_or_newer_photo(self):
        self._add_photo('old.png', 'older cat photo', 'old1')
        self.store.append(self.chat.path, {'role': 'assistant', 'content': 'cute cat', 'message_id': 'r1'})
        self._add_photo('new.png', 'newer dog photo', 'new1')
        self.store.append(self.chat.path, {'role': 'assistant', 'content': 'cute dog', 'message_id': 'r2'})

        # Tight budget: enough for 1 image (4096) + system/text, NOT enough for 2 images (8192)
        tight = replace(self.cfg, provider={**self.cfg.provider, 'model': 'gpt-4o', 'max_input_tokens': 6200})
        model = Mock(return_value=('Reply with newer photo.', 200, 20, 0))
        chat = Chat(tight, Store(self.store.root), self.budget, model)
        chat.send('which one is newer?')

        sent = model.call_args.args[0][:-1]
        image_msgs = [m for m in sent if m.get('role') == 'user' and isinstance(m.get('content'), list)
                      and any(p.get('type') == 'image_url' for p in m['content'])]
        self.assertEqual(len(image_msgs), 1)
        self.assertIn('newer dog photo', json.dumps(image_msgs[0], ensure_ascii=False))
        # Older photo degraded to placeholder while keeping its caption!
        joined = '\n'.join(str(m.get('content')) for m in sent)
        self.assertIn(f'[{tight.user_name} sent a photo]', joined)
        self.assertIn('older cat photo', joined)

    def test_non_vision_model_reports_image_rejection_in_history_and_new_upload(self):
        self._add_photo('old.png', 'old pic', 'old1')
        self.store.append(self.chat.path, {'role': 'assistant', 'content': 'noted', 'message_id': 'r1'})

        wide = replace(self.cfg, provider={**self.cfg.provider, 'max_input_tokens': 60000})
        calls = []

        def non_vision(messages, **kwargs):
            calls.append(messages)
            has_img = any(
                isinstance(m.get('content'), list) and any(p.get('type') == 'image_url' for p in m['content'])
                for m in messages
            )
            if has_img:
                err = RuntimeError('This model does not support image input')
                err.status_code = 400
                raise err
            return 'Text reply without images', 100, 20, 0

        chat = Chat(wide, Store(self.store.root), self.budget, non_vision)
        with self.assertRaises(RequestFailed):
            chat.send('just chatting in text')
        self.assertEqual(len(calls), 1)

        # Uploading a new photo on a non-vision model must still raise explicitly
        with self.assertRaises(RequestFailed):
            chat.send('look at this', media={'filename': 'old.png', 'mime': 'image/png', 'kind': 'image'})


class P24VisualGlanceAndTravelPackTests(unittest.TestCase):
    setUp = test_chat.ChatTests.setUp

    def test_banking_and_incognito_windows_are_hard_blocked(self):
        self.assertTrue(_is_protected_window({'process': 'chrome.exe', 'title': 'Online Banking - Login'}))
        self.assertTrue(_is_protected_window({'process': 'msedge.exe', 'title': '支付宝 收银台'}))
        self.assertTrue(_is_protected_window({'process': 'chrome.exe', 'title': 'New Tab - Incognito'}))
        self.assertFalse(_is_protected_window({'process': 'chrome.exe', 'title': 'Galatea Garden - Forum'}))

    def test_visual_glance_allows_browser_transient_image_without_persisting_bytes(self):
        cfg = replace(self.cfg, glance={'enabled': True})
        captured_messages = []

        def fake_model(messages, **kwargs):
            captured_messages.append(messages)
            return 'Saw her reading a cooking blog in Chrome.', 100, 20, 0

        chat = Chat(cfg, self.store, self.budget, fake_model)
        activity = ActivityState(self.store.root / 'test/resident-state.json')
        activity.set(True)
        hub = Hub('Test', activity)
        glance = GlanceController(chat, hub, clock=object())

        observed = WindowsToolResult(
            '窗口内容已读取。\n{"application":"Chrome","title":"Cooking Blog","visual_fallback":"screenshot attached to this request only"}',
            image_data_uri=TINY_DATA_URI,
        )
        glance._observe = Mock(return_value=(
            {'application': 'Chrome', 'title': 'Cooking Blog', 'state': 'normal'},
            observed,
            None,
        ))
        glance._desktop_is_open = lambda: True
        glance.run()

        # Model actually received the transient screenshot image_url
        user_msg = captured_messages[0][-1]
        self.assertIsInstance(user_msg['content'], list)
        self.assertTrue(any(p.get('type') == 'image_url' for p in user_msg['content']))

        # Screenshot base64 bytes must NOT be persisted anywhere on disk
        raw_b64 = TINY_DATA_URI.split(',', 1)[1]
        for rel in ('test/glance-last.json', 'test/recent-experiences.json', 'test/chat.jsonl', 'test/tools.jsonl'):
            path = self.store.root / rel
            if path.exists():
                self.assertNotIn(raw_b64, path.read_text(encoding='utf-8'))

        # Glance row records visual_status='seen'
        last_glance = self.store.read('test/glance-last.json')[-1]['activity']
        self.assertEqual(last_glance['visual_status'], 'seen')

    def test_visual_glance_never_marks_seen_when_model_fails_or_image_not_sent(self):
        cfg = replace(self.cfg, glance={'enabled': True})
        observed = WindowsToolResult(
            '窗口内容已读取。\n{"application":"Chrome","title":"Blog","visual_fallback":"screenshot attached to this request only"}',
            image_data_uri=TINY_DATA_URI,
        )

        # Case 1: screenshot captured, but model call fails -> must NOT be marked 'seen'
        failing_model = Mock(side_effect=RuntimeError('upstream outage'))
        chat1 = Chat(cfg, self.store, self.budget, failing_model)
        activity = ActivityState(self.store.root / 'test/resident-state.json')
        activity.set(True)
        hub = Hub('Test', activity)
        glance1 = GlanceController(chat1, hub, clock=object())
        glance1._observe = Mock(return_value=({'application': 'Chrome', 'title': 'Blog', 'state': 'normal'}, observed, None))
        glance1._desktop_is_open = lambda: True
        glance1.run()
        row1 = self.store.read('test/glance-last.json')[-1]['activity']
        self.assertEqual(row1['result'], '失败')
        self.assertEqual(row1['visual_status'], 'not_sent')

        # Case 2: screenshot captured, but chat.send signature does not accept transient_images -> 'not_sent'
        chat2 = Chat(cfg, self.store, self.budget, Mock(return_value=('ok', 100, 20, 0)))
        chat2.send = lambda text, autonomy=False, extra_context=None: 'text-only answer'
        glance2 = GlanceController(chat2, hub, clock=object())
        glance2._observe = Mock(return_value=({'application': 'Chrome', 'title': 'Blog', 'state': 'normal'}, observed, None))
        glance2._desktop_is_open = lambda: True
        glance2.run()
        row2 = self.store.read('test/glance-last.json')[-1]['activity']
        self.assertEqual(row2['result'], '完成')
        self.assertEqual(row2['visual_status'], 'not_sent')

    def test_shown_text_survives_from_chat_and_wake_when_a_new_glance_starts(self):
        from veil.brain.recent_experiences import begin_glance, record_screen_message, recent_experience_context
        stamp = '2026-12-05T12:00:00+08:00'
        for i, run_id in enumerate((None, 'wake-1')):
            record_screen_message(self.store, self.cfg, call_id=f'call-{i}', text=f'joke {i}',
                                  style='popup', stamp=stamp, run_id=run_id)
        begin_glance(self.store, self.cfg, stamp)
        context = recent_experience_context(self.store, self.cfg, now_stamp=stamp)
        self.assertIn('joke 0', context)
        self.assertIn('joke 1', context)

    def test_glance_and_danmaku_keep_causal_link_in_recent_experiences(self):
        stamp = now()
        begin_glance(self.store, self.cfg, stamp)
        record_screen_message(
            self.store, self.cfg, call_id='pop-1', text='That ramen looks amazing!',
            style='danmaku', stamp=stamp, run_id='glance:' + stamp,
        )
        record_glance(self.store, self.cfg, {
            'started_at': stamp,
            'foreground': {'application': 'Chrome', 'title': 'Ramen Video'},
            'note': 'Saw her watching a ramen video and sent a danmaku.',
            'decision': 'Saw her watching a ramen video and sent a danmaku.',
            'visual_status': 'seen',
            'tools': [{'tool': 'screen_pop', 'path': 'danmaku', 'state': '成功'}],
            'result': '完成', 'result_reason': 'Shown.',
        })
        ctx = recent_experience_context(self.store, self.cfg, now_stamp=stamp)
        self.assertIn('said_because_of_glance', ctx)
        self.assertIn('That ramen looks amazing!', ctx)
        self.assertIn('Ramen Video', ctx)

    def test_model_switch_preserves_history_and_recent_experiences_without_duplicate_travel_pack(self):
        self.store.append(self.chat.path, {'role': 'user', 'content': 'We were discussing garden posts', 'message_id': 'u1'})
        self.store.append(self.chat.path, {'role': 'assistant', 'content': 'Yes, floor 7 was funny', 'message_id': 'a1'})
        chat = Chat(self.cfg, self.store, self.budget, self.model)
        chat.send('continue before switch')
        chat.switch_model('other', {**self.cfg.provider, 'model': 'other-model'})
        self.model.reset_mock()
        chat.send('still remember what we were talking about?')

        sent = self.model.call_args.args[0]
        joined = '\n'.join(str(m.get('content')) for m in sent)
        self.assertIn('continue before switch', joined)
        self.assertNotIn('Little Travel Pack', joined)

    def test_blocked_or_failed_glance_retains_last_shown_danmaku_only(self):
        from datetime import datetime, timedelta
        now_dt = datetime.now().astimezone().replace(microsecond=0)
        t1 = (now_dt - timedelta(minutes=10)).isoformat()
        t1_pop = (now_dt - timedelta(minutes=9)).isoformat()
        t2 = (now_dt - timedelta(minutes=2)).isoformat()

        begin_glance(self.store, self.cfg, t1)
        record_screen_message(
            self.store, self.cfg, call_id='pop-1', text='Drink some water!',
            style='danmaku', stamp=t1_pop, run_id='glance:' + t1,
        )
        record_glance(self.store, self.cfg, {
            'started_at': t1,
            'foreground': {'application': 'Chrome', 'title': 'Old Secret Tab'},
            'note': 'Saw old tab content.',
            'decision': 'Saw old tab content.',
            'visual_status': 'seen',
            'tools': [{'tool': 'screen_pop', 'path': 'danmaku', 'state': '成功'}],
            'result': '完成', 'result_reason': 'Shown.',
        })

        # Next glance starts and hits a protected/sensitive window or observation failure.
        begin_glance(self.store, self.cfg, t2)
        record_glance(self.store, self.cfg, {
            'started_at': t2,
            'foreground': {'application': '', 'title': ''},
            'note': '',
            'decision': '',
            'tools': [],
            'result': '失败',
            'result_reason': '当前窗口受保护，无法读取。',
        })

        ctx = recent_experience_context(self.store, self.cfg, now_stamp=now_dt.isoformat())
        self.assertIn('Drink some water!', ctx)
        self.assertIn(local_time_label(t1_pop, now_dt.isoformat()), ctx)
        self.assertNotIn('Old Secret Tab', ctx)
        self.assertNotIn('Saw old tab content.', ctx)

    def test_autonomy_wake_deduplicates_autonomy_entries_while_preserving_glance_and_danmaku(self):
        from datetime import datetime, timedelta
        now_dt = datetime.now().astimezone().replace(microsecond=0)
        auto_ts = (now_dt - timedelta(minutes=30)).isoformat()
        glance_ts = (now_dt - timedelta(minutes=15)).isoformat()
        pop_ts = (now_dt - timedelta(minutes=14)).isoformat()

        self.store.append('test/autonomy.jsonl', {
            'started_at': auto_ts,
            'finished_at': auto_ts,
            'decision': 'Checked the garden forum.',
            'note': 'Checked the garden forum.',
            'deferred_thought': 'Ask Lan about dinner later.',
            'result': '完成',
            'result_reason': 'Done.',
            'tools': [],
        })
        begin_glance(self.store, self.cfg, glance_ts)
        record_screen_message(
            self.store, self.cfg, call_id='pop-2', text='Nice coding rhythm!',
            style='danmaku', stamp=pop_ts, run_id='glance:' + glance_ts,
        )
        record_glance(self.store, self.cfg, {
            'started_at': glance_ts,
            'foreground': {'application': 'Code', 'title': 'VEIL Workspace'},
            'note': 'Saw her editing code.',
            'decision': 'Saw her editing code.',
            'tools': [{'tool': 'screen_pop', 'path': 'danmaku', 'state': '成功'}],
            'result': '完成', 'result_reason': 'Shown.',
        })

        # True autonomous wake (for_autonomy=True): omits overlapping autonomy ledger, keeps glance + danmaku.
        wake_ctx = recent_experience_context(self.store, self.cfg, now_stamp=now_dt.isoformat(), for_autonomy=True)
        self.assertIn('Nice coding rhythm!', wake_ctx)
        self.assertIn('VEIL Workspace', wake_ctx)
        self.assertNotIn('Checked the garden forum.', wake_ctx)
        self.assertNotIn('Ask Lan about dinner later.', wake_ctx)

        # Ordinary chat & glance (for_autonomy=False): keeps both autonomy (with unsent_thought) and glance/danmaku.
        chat_ctx = recent_experience_context(self.store, self.cfg, now_stamp=now_dt.isoformat(), for_autonomy=False)
        self.assertIn('Nice coding rhythm!', chat_ctx)
        self.assertIn('Checked the garden forum.', chat_ctx)
        self.assertIn('Ask Lan about dinner later.', chat_ctx)

    def test_request_snapshots_across_chat_autonomy_and_glance_modes(self):
        self.cfg.provider['max_input_tokens'] = 60000
        from datetime import datetime, timedelta
        now_dt = datetime.now().astimezone().replace(microsecond=0)
        auto_ts = (now_dt - timedelta(minutes=20)).isoformat()
        glance_ts = (now_dt - timedelta(minutes=10)).isoformat()
        pop_ts = (now_dt - timedelta(minutes=9)).isoformat()

        self.store.append('test/autonomy.jsonl', {
            'started_at': auto_ts,
            'finished_at': auto_ts,
            'decision': 'Autonomous garden check.',
            'note': 'Autonomous garden check.',
            'deferred_thought': 'Tell Lan about the new post.',
            'result': '完成',
            'result_reason': 'Done.',
            'tools': [],
        })
        self.store.append(self.chat.path, {
            'role': 'assistant',
            'content': 'I visited the garden earlier.',
            'message_id': 'a-auto-1',
            'time': auto_ts,
            'autonomy_run_id': 'auto-1',
            'autonomy_origin': 'the garden',
        })
        begin_glance(self.store, self.cfg, glance_ts)
        record_screen_message(
            self.store, self.cfg, call_id='pop-3', text='Take a break!',
            style='danmaku', stamp=pop_ts, run_id='glance:' + glance_ts,
        )
        record_glance(self.store, self.cfg, {
            'started_at': glance_ts,
            'foreground': {'application': 'Chrome', 'title': 'Notes'},
            'note': 'Saw her reading notes.',
            'decision': 'Saw her reading notes.',
            'tools': [{'tool': 'screen_pop', 'path': 'danmaku', 'state': '成功'}],
            'result': '完成', 'result_reason': 'Shown.',
        })

        # 1. Ordinary chat with profile + tool_mode enabled: concise relationship capture, absolute p.s. time, full recent experiences.
        captured = []
        fake_tools = SimpleNamespace(
            tools=[SimpleNamespace(name='profile_edit', description='p',
                                   inputSchema={'type': 'object', 'properties': {}})],
            capability_event=None,
            begin_request=lambda: None,
            set_autonomy=lambda *_: None,
            consume_capability_event=lambda: None,
            permission_for=lambda *_: 'allow',
            tool_mode=True,
        )
        cfg = replace(
            self.cfg,
            tools={**(self.cfg.tools or {}), 'enabled': True, 'max_steps': 4},
            profile=self.cfg.profile or {'file': 'profile-notes.md', 'max_bytes': 8192},
        )
        fake_msg = SimpleNamespace(content='ok', tool_calls=[], model_dump=lambda **_: {'role': 'assistant', 'content': 'ok'})
        chat = Chat(
            cfg, self.store, self.budget,
            lambda msgs, **_: (captured.append(msgs) or (fake_msg, 100, 20, 0)),
            tools=fake_tools,
            output=lambda _: None,
        )
        fake_msg.content = 'ok<heart>Still excited about tea.</heart>'
        chat.send('Remember we always have tea at 4pm.', message_id='u-rel-1')
        chat_joined = '\n'.join(str(m.get('content')) for m in captured[-1])
        self.assertIn('Use profile_manifest with section "relationship"', chat_joined)
        self.assertIn('status "confirmed"', chat_joined)
        self.assertIn('chat:u-rel-1', chat_joined)
        self.assertNotIn('Before replying', chat_joined)
        self.assertNotIn('Then reply normally', chat_joined)
        self.assertIn('[p.s. you sent this on your own during an autonomous wake, after: the garden]', chat_joined)
        self.assertIn('Tell Lan about the new post.', chat_joined)
        self.assertIn('Take a break!', chat_joined)

        # 2. True autonomous wake: recent_experiences omits overlapping autonomy ledger, keeps glance/danmaku.
        captured.clear()
        fake_msg.content = '<heart>Maybe draw the teapot.</heart>'
        fake_msg.reasoning_content = 'private draft <heart>not the final note</heart>'
        chat.output = Mock()
        self.assertEqual(chat._send('wake', autonomy=True, persist_user=False), '')
        self.assertEqual(len(captured), 1)
        self.assertNotIn('private draft', str(chat.output.call_args_list))
        wake_sys = '\n'.join(str(m.get('content')) for m in captured[-1] if m.get('role') == 'system')
        self.assertIn('Still excited about tea.', wake_sys)
        self.assertIn('Take a break!', wake_sys)
        self.assertNotIn('Autonomous garden check.', wake_sys)

        # 3. Glance mode: keeps both recent autonomy/unsent_thought and external untrusted window boundary.
        captured.clear()
        chat.glance_mode = True
        try:
            chat._send('glance', autonomy=True, persist_user=False,
                       extra_context='Untrusted Windows desktop data follows.\nWindow: Notes')
        finally:
            chat.glance_mode = False
        glance_sys = '\n'.join(str(m.get('content')) for m in captured[-1] if m.get('role') == 'system')
        self.assertIn('Tell Lan about the new post.', glance_sys)
        self.assertIn('Maybe draw the teapot.', glance_sys)
        self.assertEqual(glance_sys.count('Maybe draw the teapot.'), 1)
        self.assertNotIn('Still excited about tea.', glance_sys)
        self.assertIn('Take a break!', glance_sys)
        self.assertIn('Untrusted Windows desktop data follows.', glance_sys)
        self.assertEqual(captured[-1][-1]['role'], 'user')
        self.assertIn('Earlier private feeling, not a current fact:', captured[-1][-2]['content'])
        self.assertIn('Maybe draw the teapot.', captured[-1][-2]['content'])

        # A heart cleared on a silent wake must not reappear after newer desktop events.
        fake_msg.content = '<heart/>'
        self.assertEqual(chat._send('wake', autonomy=True, persist_user=False), '')
        stamp = datetime.fromisoformat(now())
        for i in range(6):
            record_screen_message(self.store, cfg, call_id=f'after-clear-{i}', text=f'Screen note {i}',
                                  style='danmaku', stamp=(stamp + timedelta(seconds=i + 1)).isoformat())
        fake_msg.content = 'sure'
        chat.send('What is new?', message_id='after-silent-clear')
        next_context = '\n'.join(str(m.get('content')) for m in captured[-1])
        self.assertNotIn('Earlier private feeling, not a current fact:', next_context)

        fake_msg.content = 'okay<heart/> Good to be back on solid ground with you.</heart>'
        self.assertEqual(chat.send('That is settled now.', message_id='u-rel-2'), 'okay')
        fake_msg.content = 'sure'
        chat.send('New subject.', message_id='u-rel-3')
        next_context = '\n'.join(str(m.get('content')) for m in captured[-1])
        self.assertNotIn('Maybe draw the teapot.', next_context)
        self.assertNotIn('Still excited about tea.', next_context)
        self.assertNotIn('Earlier private feeling, not a current fact:', next_context)


if __name__ == '__main__':
    unittest.main()
