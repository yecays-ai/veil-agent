"""P2-4: unified recent experience projection, visual glance, cross-day time, travel pack,
budget-constrained multi-batch historical photos, and autonomy cleanup."""
import base64
import json
import unittest
from dataclasses import replace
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
    PHOTO_PLACEHOLDER,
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
                    photo_captions.append(' '.join(texts))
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
        self.assertIn(PHOTO_PLACEHOLDER, joined)
        self.assertIn('older cat photo', joined)

    def test_non_vision_model_degrades_historical_photo_on_text_turn_but_errors_on_new_upload(self):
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
        reply = chat.send('just chatting in text')
        self.assertEqual(reply, 'Text reply without images')
        self.assertEqual(len(calls), 2)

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

    def test_model_switch_emits_little_travel_pack_and_records_snapshot_title(self):
        self.store.append(self.chat.path, {'role': 'user', 'content': 'We were discussing garden posts', 'message_id': 'u1'})
        self.store.append(self.chat.path, {'role': 'assistant', 'content': 'Yes, floor 7 was funny', 'message_id': 'a1'})
        chat = Chat(self.cfg, self.store, self.budget, self.model)
        chat.send('continue before switch')
        # Switch model -> triggers Little Travel Pack on the very next turn
        chat.switch_model('other', {**self.cfg.provider, 'model': 'other-model'})
        self.model.reset_mock()
        chat.send('still remember what we were talking about?')

        sent = self.model.call_args.args[0]
        joined = '\n'.join(str(m.get('content')) for m in sent if m.get('role') == 'system')
        self.assertIn('Little Travel Pack (model switched', joined)
        self.assertIn('continue before switch', joined)

        # Verify request snapshot labels it as '小旅行包'
        snaps = request_snapshots.recent(self.store.root, self.cfg.id)
        self.assertTrue(snaps)
        latest = request_snapshots.get(self.store.root, self.cfg.id, snaps[0]['request_id'])
        titles = [b.get('title') for b in latest.get('blocks', [])]
        self.assertIn('小旅行包', titles)

        # Consumed after successful turn
        self.model.reset_mock()
        chat.send('next turn after switch')
        sent2 = self.model.call_args.args[0]
        joined2 = '\n'.join(str(m.get('content')) for m in sent2 if m.get('role') == 'system')
        self.assertNotIn('Little Travel Pack', joined2)


if __name__ == '__main__':
    unittest.main()
