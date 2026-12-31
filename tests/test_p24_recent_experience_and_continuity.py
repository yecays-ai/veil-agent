from tests.chat_fixture import _model_script, _text_message, _tool_message
from veil.chat.turn import BackgroundContext

"""P2-4: unified recent experience projection, visual glance, cross-day time, travel pack,
budget-constrained multi-batch historical photos, and autonomy cleanup."""
import base64
import json
import unittest
from dataclasses import replace
from unittest.mock import Mock

import test_chat

from veil.autonomy.glance import GlanceController
from veil.brain.recent_experiences import recent_experience_context
from veil.core.agent_types import RequestFailed
from veil.core.veil_agent import ActivityState, Chat, Store
from veil.life.life_state import local_time_label
from veil.server.web_agent import Hub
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
        before = datetime(2026, 12, 1, 23, 55, tzinfo=local_tz).isoformat()
        after = datetime(2026, 12, 2, 0, 5, tzinfo=local_tz).isoformat()
        from veil.chat.request_context import with_timeline
        text = with_timeline('Hello', before, after)
        self.assertIn('minutes later', text)
        self.assertEqual(text.count('2026-12-02 00:05'), 1)

    def test_local_time_label_distinguishes_today_yesterday_and_utc(self):
        ref = '2026-12-02T19:30:00+08:00'
        self.assertEqual(local_time_label('2026-12-02T09:15:00+08:00', ref), 'today 09:15')
        self.assertEqual(local_time_label('2026-12-01T23:50:00+08:00', ref), 'yesterday 23:50')
        # UTC 2026-12-01T16:10:00Z == 2026-12-02T00:10:00+08:00 (today in +08:00!)
        self.assertEqual(local_time_label('2026-12-01T16:10:00Z', ref), 'today 00:10')
        self.assertEqual(local_time_label('2026-11-28T14:00:00+08:00', ref), '2026-11-28 14:00')


    def test_history_rows_carry_one_absolute_minute_per_group(self):
        from veil.chat.request_context import (
            autonomy_message_facts,
            model_history_messages,
        )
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

    def test_ps_is_written_once_per_wake_with_the_fixed_silence_facts(self):
        from veil.chat.request_context import (
            autonomy_message_facts,
            model_history_messages,
        )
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

        def ps_of(content):
            return [line for line in str(content).splitlines() if line.startswith('[p.s.')]

        without_user = model_history_messages(None, rows[1:], '[photo]', autonomy_facts=facts)
        self.assertEqual(ps_of(out[1]['content']), ps_of(without_user[0]['content']))
        without_first_wake = model_history_messages(None, rows[2:], '[photo]', autonomy_facts=facts)
        self.assertNotIn('p.s.', without_first_wake[0]['content'])
        self.assertIn('p.s.', without_first_wake[1]['content'])
        appended = [*rows, {'role': 'user', 'content': 'back', 'time': '2026-12-11T19:00:00+08:00',
                            'message_id': 'u2'}]
        later = model_history_messages(None, appended, '[photo]',
                                       autonomy_facts=autonomy_message_facts(appended))
        self.assertEqual(later[1]['content'], out[1]['content'])


class P24PhotoHistoryAndBudgetTests(unittest.TestCase):
    setUp = test_chat.ChatTests.setUp

    def _add_photo(self, filename, caption, msg_id, data=TINY_PNG):
        folder = self.store.root / self.cfg.id / 'media'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / filename).write_bytes(data)
        self.store.append(self.chat.path, {
            'role': 'user', 'content': caption, 'message_id': msg_id, 'request_id': msg_id,
            'media': {'filename': filename, 'mime': 'image/png', 'kind': 'image'},
        })

    def test_search_reopens_my_sent_picture_from_the_snapshot(self):
        import re

        from veil.chat import bubbles
        from veil.chat.attachment_utils import MediaFiles, inspect_attachment

        files = MediaFiles(self.store.root / self.cfg.id / 'media')
        self.chat.attachment_reader = lambda _: dict(inspect_attachment('kite.png', TINY_PNG), data=TINY_PNG)
        self.chat.attachment_saver = files.save_attachment
        self.assertEqual(bubbles.send_message(self.chat, {'text': 'Blue kite', 'file': 'lab/kite.png'}, 'send')[1], '成功')

        def model(messages, **kwargs):
            results = [m['content'] for m in messages if m['role'] == 'tool']
            if not results:
                args = {'keywords': ['kite']}
            elif len(results) == 1:
                args = {'message_id': re.search(r'\[(chat:[^\]]+)\] Blue kite', results[0]).group(1)}
            else:
                self.assertIn(TINY_DATA_URI, str(messages))
                return _text_message('Reopened the saved image.'), 100, 10, 0
            return _tool_message((str(len(results)), 'dig_back', args)), 100, 10, 0

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 4},
                      provider={**self.cfg.provider, 'max_input_tokens': 60000})
        reopened = Chat(cfg, Store(self.store.root), self.budget, model,
                        tools=test_chat._tool_fixture(invoke=Mock()), output=lambda _: None)
        reopened.send('Look at the picture you shared.')
        self.assertEqual(self.store.read(self.chat.path)[-1]['content'], 'Reopened the saved image.')

    def test_sent_photo_pages_long_caption_even_when_file_is_gone(self):
        from veil.chat import bubbles
        from veil.chat.attachment_utils import MediaFiles, inspect_attachment
        from veil.chat.chat_search import query_chat_history

        files = MediaFiles(self.store.root / self.cfg.id / 'media')
        self.chat.attachment_reader = lambda _: dict(inspect_attachment('kite.png', TINY_PNG), data=TINY_PNG)
        self.chat.attachment_saver = files.save_attachment
        self.chat.output = lambda _: None
        caption = '蓝风筝' * 1100 + '末尾'
        self.assertEqual(bubbles.send_message(self.chat, {'text': caption, 'file': 'lab/kite.png'}, 'send')[1], '成功')
        row = self.store.read(self.chat.path)[-1]

        def query(**args):
            return query_chat_history(self.chat, {'message_id': row['message_id'], **args}, None)

        first, status = query()
        self.assertEqual(status, '成功')
        self.assertEqual(first.image_data_uris, [TINY_DATA_URI])
        page = json.loads(first)
        (files.root / row['attachments'][0]['filename']).unlink()
        tail, status = query(offset=page['next_offset'], version=page['version'])
        self.assertEqual(status, '成功')
        self.assertFalse(hasattr(tail, 'image_data_uris'))
        self.assertTrue((page['text'] + json.loads(tail)['text']).endswith(caption))
        self.assertEqual(query(offset=page['next_offset'], version='stale')[1], '被拒绝')
        missing, status = query()
        self.assertEqual(status, '出错')
        self.assertIn('unavailable', json.loads(missing)['photo'])
        self.assertEqual(json.loads(missing)['version'], page['version'])

    def test_exact_search_reopens_saved_text_and_projects_documents_only_when_supported(self):
        from veil.chat.attachment_utils import (
            MediaFiles,
            inspect_attachment,
            project_media,
        )
        from veil.chat.chat_search import query_chat_history

        files = MediaFiles(self.store.root / self.cfg.id / 'media')
        raw = b'original draft'
        item = files.save_attachment(dict(inspect_attachment('kite.txt', raw), data=raw))
        self.store.append(self.chat.path, dict(role='assistant', message_id='draft', content='kite', attachments=[item]))
        self.assertIn('original draft', query_chat_history(self.chat, {'message_id': 'draft'}, None)[0])
        for mid, kind, mime, suffix, data in (
            ('a' * 32, 'file', 'application/pdf', '.pdf', b'%PDF-1.4'),
            ('b' * 32, 'video', 'video/mp4', '.mp4', b'0000ftypisom'),
        ):
            media = dict(id=mid, kind=kind, mime=mime, filename=mid + suffix)
            path = files.root / media['filename']
            path.write_bytes(data)
            self.store.append(self.chat.path, dict(role='user', message_id=mid, content='kite', media=media))
            result, _ = query_chat_history(self.chat, {'message_id': mid}, None)
            messages = [result.document_message]
            self.assertIn('omitted', str(project_media(messages, files=False)))
            parts = project_media(messages, protocol='gemini_native', video=True, media_dir=files.root)
            self.assertIn(base64.b64encode(data).decode(), str(parts))
            path.unlink()
            self.assertIn('unavailable', str(project_media(messages, protocol='gemini_native', video=True, media_dir=files.root)))

    def test_older_photos_roll_out_and_exact_chat_search_delivers_original(self):
        # The recalled file must have different bytes from every other fixture.
        a1 = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC')
        self._add_photo('batch-a1.png', 'batch A first photo', 'a1', a1)
        self._add_photo('batch-a2.png', 'batch A second photo', 'a2')
        self.store.append(self.chat.path, {'role': 'assistant', 'content': 'saw batch A', 'message_id': 'r1'})
        # 4 intermediate text turns move batch A outside the nearby window.
        for i in range(4):
            self.store.append(self.chat.path, {'role': 'user', 'content': f'text turn {i}', 'message_id': f'u{i}'})
            self.store.append(self.chat.path, {'role': 'assistant', 'content': f'reply {i}', 'message_id': f'ar{i}'})
        # Batch B: 1 new photo
        self._add_photo('batch-b1.png', 'batch B new photo', 'b1')
        self.store.append(self.chat.path, {'role': 'assistant', 'content': 'saw batch B', 'message_id': 'r2'})

        wide = replace(self.cfg, provider={**self.cfg.provider, 'model': 'deepseek-chat', 'max_input_tokens': 60000})
        model, sent = _model_script(
            _tool_message(('old-photo', 'dig_back', {'message_id': 'chat:a1'})),
            _text_message('Compared the original with the recent photo.'))
        reopened = Chat(replace(wide, tools={'enabled': True, 'max_steps': 3}),
                        Store(self.store.root), self.budget, model,
                        tools=test_chat._tool_fixture(invoke=Mock()), output=lambda _: None)
        reopened.send('compare batch A first photo with batch B')

        first, final = sent[0][0], sent[-1][0]
        photos = lambda rows: [m for m in rows if isinstance(m.get('content'), list)
                               and any(p.get('type') == 'image_url' for p in m['content'])]
        self.assertEqual(len(photos(first)), 1)
        self.assertIn('chat:b1', str(photos(first)[0]))
        for mid, caption in [('a1', 'batch A first photo'), ('a2', 'batch A second photo')]:
            self.assertIn('chat:' + mid, str(first))
            self.assertIn(caption, str(first))
        self.assertEqual(len(photos(final)), 2)
        self.assertIn('data:image/png;base64,' + base64.b64encode(a1).decode(), str(photos(final)[-1]))
        self.assertIn('Photo 1/1 of chat:a1', str(final))
        self.assertEqual((self.store.root / self.cfg.id / 'media' / 'batch-a1.png').read_bytes(), a1)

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
        # Older photo degraded to placeholder while keeping its caption and lookup ID!
        joined = '\n'.join(str(m.get('content')) for m in sent)
        self.assertIn(f'[{tight.user_name} sent a photo]', joined)
        self.assertIn('older cat photo', joined)
        self.assertIn('chat:old1', joined)

    def test_album_exact_index_recalled_and_missing_original(self):
        from veil.chat.chat_search import query_chat_history
        from veil.windows.windows_observer import observation_image_message

        folder = self.store.root / self.cfg.id / 'media'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'first.png').write_bytes(TINY_PNG)
        gif = base64.b64decode('R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7')
        (folder / 'second.gif').write_bytes(gif)
        row = {'role': 'user', 'content': 'album', 'message_id': 'album1',
               'media': {'filename': 'first.png', 'mime': 'image/png', 'kind': 'image',
                         'album': [{'filename': 'second.gif', 'mime': 'image/gif'}]}}
        self.store.append(self.chat.path, row)
        self.store.append(self.chat.path, {**row, 'message_id': 'withdrawn', 'recalled': True})
        wrap = lambda _kind, _label, value: value
        query = lambda **args: query_chat_history(self.chat, args, wrap)[0]
        self.assertIn('Photo 1/2', query(message_id='album1'))
        selected = query(message_id='album1', image_index=2)
        self.assertIn('Photo 2/2', selected)
        image = observation_image_message(selected)['content'][-1]['image_url']['url']
        self.assertEqual(base64.b64decode(image.split(',')[1]), gif)
        self.assertIsNone(observation_image_message(query(message_id='withdrawn')))
        self.assertIsNone(observation_image_message(query(message_id='album1', image_index=3)))
        (folder / 'second.gif').unlink()
        missing = query(message_id='album1', image_index=2)
        self.assertIn('Original photo unavailable', missing)
        self.assertIsNone(observation_image_message(missing))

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

    def test_glance_delivers_transient_images_only_and_records_honest_outcomes(self):
        cfg = replace(self.cfg, glance={'enabled': True})
        activity = ActivityState(self.store.root / 'test/resident-state.json')
        activity.set(True)
        hub = Hub('Test', activity)
        window = {'application': 'Chrome', 'title': 'Blog', 'state': 'normal'}
        observed = WindowsToolResult('窗口内容已读取。', image_data_uri=TINY_DATA_URI)
        cases = [
            (observed, 'Saw a cooking blog.', '完成', 'seen'),
            (observed, RuntimeError('upstream outage'), '失败', 'not_sent'),
            ('Window title only: Blog', 'The title says Blog.', '完成', 'unavailable'),
        ]
        for observation, answer, result, visual_status in cases:
            with self.subTest(visual_status=visual_status):
                model, sent = _model_script(answer)
                chat = Chat(cfg, self.store, self.budget, model)
                glance = GlanceController(chat, hub, clock=object())
                glance._observe = Mock(return_value=(window, observation, None))
                glance._desktop_is_open = lambda: True
                glance.run()
                [[messages, _]] = sent
                content = messages[-1]['content']
                if observation is observed:
                    self.assertTrue(any(part['type'] == 'image_url' for part in content))
                else:
                    self.assertIsInstance(content, str)
                record = self.store.read('test/glance-last.json')[-1]['activity']
                self.assertEqual((record['result'], record['visual_status']), (result, visual_status))

        raw_b64 = TINY_DATA_URI.split(',', 1)[1]
        for rel in ('test/glance-last.json', 'test/recent-experiences.json', 'test/chat.jsonl', 'test/tools.jsonl'):
            path = self.store.root / rel
            if path.exists():
                self.assertNotIn(raw_b64, path.read_text(encoding='utf-8'))

    def test_blocked_or_failed_glance_retains_last_shown_danmaku_only(self):
        from datetime import datetime, timedelta
        now_dt = datetime.now().astimezone().replace(microsecond=0)
        t1 = (now_dt - timedelta(minutes=10)).isoformat()
        t1_pop = (now_dt - timedelta(minutes=9)).isoformat()
        t2 = (now_dt - timedelta(minutes=2)).isoformat()

        self.store.append('test/tools.jsonl', {'tool': 'ambush_screen', 'call_id': 'pop-1',
                          'screen_pop_text': 'Drink some water!', 'screen_pop_style': 'danmaku',
                          'time': t1_pop, 'autonomy_run_id': 'glance:' + t1, 'screen_pop_event': 'shown'})
        self.store.replace('test/glance-last.json', {'activity': {
            'started_at': t1,
            'foreground': {'application': 'Chrome', 'title': 'Old Secret Tab'},
            'note': 'Saw old tab content.',
            'decision': 'Saw old tab content.',
            'visual_status': 'seen',
            'tools': [{'tool': 'ambush_screen', 'path': 'danmaku', 'state': '成功'}],
            'result': '完成', 'result_reason': 'Shown.',
        }})

        # Next glance starts and hits a protected/sensitive window or observation failure.
        self.store.replace('test/glance-last.json', {'activity': {
            'started_at': t2,
            'foreground': {'application': '', 'title': ''},
            'note': '',
            'decision': '',
            'tools': [],
            'result': '失败',
            'result_reason': '当前窗口受保护，无法读取。',
        }})

        ctx = recent_experience_context(self.store, self.cfg, now_stamp=now_dt.isoformat())
        self.assertNotIn('Drink some water!', ctx)
        from veil.interaction import visible_tool_timeline
        receipts = visible_tool_timeline(self.store.read('test/tools.jsonl'), t1)
        self.assertEqual(receipts[0]['time'], t1_pop)
        self.assertIn('Drink some water!', receipts[0]['content'])
        self.assertEqual(visible_tool_timeline(self.store.read('test/tools.jsonl'), t2), [])
        self.assertNotIn('Old Secret Tab', ctx)
        self.assertNotIn('Saw old tab content.', ctx)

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
        self.store.append('test/tools.jsonl', {'tool': 'ambush_screen', 'call_id': 'pop-3',
                          'screen_pop_text': 'Take a break!', 'screen_pop_style': 'danmaku',
                          'time': pop_ts, 'autonomy_run_id': 'glance:' + glance_ts, 'screen_pop_event': 'shown'})
        self.store.replace('test/glance-last.json', {'activity': {
            'started_at': glance_ts,
            'foreground': {'application': 'Chrome', 'title': 'Notes'},
            'note': 'Saw her reading notes.',
            'decision': 'Saw her reading notes.',
            'tools': [{'tool': 'ambush_screen', 'path': 'danmaku', 'state': '成功'}],
            'result': '完成', 'result_reason': 'Shown.',
        }})

        model, sent = _model_script('Sure.', 'Okay.', 'Got it.')
        chat = Chat(self.cfg, self.store, self.budget, model)
        for glance, autonomy in ((False, False), (False, True), (True, True)):
            with self.subTest(glance=glance, autonomy=autonomy):
                chat.bg = BackgroundContext(glance_steps=4) if glance else None
                extra = 'Untrusted Windows desktop data follows.\nWindow: Notes' if glance else None
                chat.send('A new round.', autonomy=autonomy, persist_user=not autonomy, extra_context=extra)
                messages, _ = sent[-1]
                all_text = '\n'.join(str(m.get('content')) for m in messages)
                system = '\n'.join(str(m.get('content')) for m in messages if m['role'] == 'system')
                self.assertIn('Take a break!', system)
                self.assertEqual(system.count('Take a break!'), 1)
                self.assertIn('Chat timeline:', system)
                self.assertIn(local_time_label(pop_ts, include_seconds=True), system)
                if autonomy and not glance:
                    self.assertNotIn('Autonomous garden check.', system)
                else:
                    self.assertIn('Tell Lan about the new post.', system)
                if not autonomy:
                    self.assertIn('[p.s. you sent this on your own during an autonomous wake, after: the garden]', all_text)
                if glance:
                    self.assertIn('Untrusted Windows desktop data follows.', system)
                self.assertEqual(messages[-1]['role'], 'user')


if __name__ == '__main__':
    unittest.main()
