from veil.server.chat_timeline import message_action
import json
import base64
import hashlib
import socket
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from tests.timeline_support import timeline_texts, without_time
import urllib.error
import urllib.request
from pathlib import Path
from dataclasses import replace
from decimal import Decimal
from unittest.mock import Mock, patch

from veil.core.veil_agent import (ActivityState, Budget, Chat, Store, UserError,
                        estimate_request_tokens, load_character, run_chat)
from veil.server.web_agent import Hub, serve_chat, start_server
from veil.chat.voice_output import clean_voice_transcript, transcribe_voice, voice_transport_category
from veil.tools.tools_agent import FilesystemTools

TOKEN = 'test-token'


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class WebTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'characters' / 'test').mkdir(parents=True)
        (root / 'persona').mkdir()
        (root / 'persona' / 'test.md').write_text('Fictional test persona', encoding='utf-8')
        (root / 'characters' / 'test' / 'character.toml').write_text('''name = "Test"
user_name = "Lan"
provider = "fake"
persona = "persona/test.md"
max_output_tokens = 50
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
''', encoding='utf-8')
        self.cfg = load_character(root, 'test')
        self.store = Store(root / 'data')
        self.model = Mock(return_value=('A fictional reply', 100, 20, 10))
        self.hub = Hub('Test', ActivityState(self.store.root / 'test' / 'resident-state.json'),
                       media_root=self.store.root / 'test' / 'media')
        self.request_number = 0
        self.port = free_port()
        self.server = start_server(self.hub, TOKEN, self.port)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, path, body=None, token=TOKEN, host=None, origin=None):
        if path == '/api/send' and body is not None:
            self.request_number += 1
            body.setdefault('request_id', f'test-request-{self.request_number}')
            if origin is None:
                origin = f'http://127.0.0.1:{self.port}'
        headers = {'X-Token': token, 'Content-Type': 'application/json'}
        if host:
            headers['Host'] = host
        if origin:
            headers['Origin'] = origin
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', headers=headers,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read() or b'{}')
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b'{}')


    def test_reacting_to_the_latest_fresh_reply_can_start_one_normal_turn(self):
        from veil.server.chat_timeline import restore_chat_timeline

        self.model.return_value = ('Caught that heart.', 100, 20, 10)
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        self.hub.ready = True
        self.hub.busy = False
        now = datetime.now(timezone.utc)

        def seed(mid, instant):
            self.store.append(chat.path, {
                'role': 'assistant', 'origin': 'reply', 'message_id': mid,
                'content': f'The pigeon has claimed my window. ({mid})', 'time': instant.isoformat()})
            chat.history, chat.rounds = chat.recent()
            restore_chat_timeline(self.hub, chat)

        def react(mid, emoji):
            return self.call('/api/message/action', {'action': 'react', 'message_id': mid, 'emoji': emoji})

        seed('old-voice', now - timedelta(minutes=10))
        self.assertEqual(react('old-voice', '❤️')[0], 200)
        self.assertTrue(self.hub.inbox.empty())
        seed('while-typing', now)
        self.hub.set_composing(True)
        self.assertEqual(react('while-typing', '❤️')[0], 200)
        self.assertTrue(self.hub.inbox.empty())
        self.hub.set_composing(False)

        seed('latest-voice', now)
        self.assertEqual(react('latest-voice', '❤️')[0], 200)
        self.assertEqual(self.hub.inbox.qsize(), 1)
        self.assertEqual(react('old-voice', '😂')[0], 200)
        self.assertEqual(self.hub.inbox.qsize(), 1)

        commands = iter((self.hub.input_fn(), '/quit'))
        run_chat(chat, input_fn=lambda _: next(commands), output=self.hub.output, start_notes=False)
        self.model.assert_called_once()
        request = self.model.call_args.args[0]
        self.assertTrue(any(m['role'] == 'system' and '<untrusted_chat_reaction>' in m['content']
                            and '❤️' in m['content'] and '[chat:latest-voice]' in m['content'] for m in request))
        self.assertEqual(1, sum('[chat:latest-voice]' in m['content'] and '❤️' in m['content']
                                for m in request if isinstance(m.get('content'), str)))
        latest = next(m['content'] for m in request
                      if m['role'] == 'assistant' and '(latest-voice)' in m['content'])
        self.assertNotIn('Reactions: Lan: ❤️', latest)
        self.assertFalse(any(row.get('role') == 'user' for row in chat._chat_rows()))
        events = self.call('/api/events')[1]['events']
        self.assertTrue(any(e['kind'] == 'assistant' and e['text'] == 'Caught that heart.' for e in events))
        self.hub.busy = False
        self.assertEqual(react('latest-voice', '')[0], 200)
        self.assertEqual(react('latest-voice', '❤️')[0], 200)
        self.assertTrue(self.hub.inbox.empty())

    def test_character_interaction_push_binds_to_the_live_phone_event(self):
        from veil.autonomy import phone_push
        from veil.chat.interactions import execute_message_interact, record_character_chat_review
        from veil.server.chat_timeline import restore_chat_timeline

        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        for key in ('older', *(f'between-{i}' for i in range(6)), 'latest'):
            self.store.append(chat.path, {'role': 'user', 'time': datetime.now(timezone.utc).isoformat(),
                                         'content': key + ' fictional note', 'message_id': key})
        chat.history, chat.rounds = chat.recent()
        restore_chat_timeline(self.hub, chat)
        def interact(key, action, **extra):
            _, state, _ = execute_message_interact(
                chat, json.dumps({'message_id': key, 'action': action, **extra}))
            self.assertEqual(state, '成功')

        with patch.object(phone_push, 'notify') as push:
            interact('latest', 'favorite', favorite=True)
            interact('latest', 'favorite', favorite=True)
            interact('latest', 'favorite', favorite=False)
            interact('older', 'react', emoji='🙂')
            interact('older', 'react', emoji='🙂')
            interact('latest', 'react', emoji='🙂')
            record_character_chat_review(chat, since='2026-12-01', found=True)
            record_character_chat_review(chat, since='2026-12-01', found=True)
            self.assertEqual(2, push.call_count)
        events = self.call('/api/events')[1]['events']
        self.assertFalse(any(e['kind'] == 'interaction_notice' for e in events))
        activity = [e for e in events if e['kind'] == 'interaction_activity']
        self.assertEqual(4, len(activity))  # favorite, old and recent reactions, one review
        self.assertIn('older fictional note', activity[1]['text'])
        self.assertIn('latest fictional note', activity[2]['text'])
        for call, notice in zip(push.call_args_list, activity[:2]):
            self.assertEqual('interaction', call.args[1])
            self.assertEqual((self.hub, notice['id']), call.kwargs['view'])
            self.assertEqual(notice['text'], call.kwargs['body'])

        reopened = Chat(self.cfg, self.store, Budget(self.store), self.model)
        replay = Hub('Test', ActivityState(self.store.root / 'test/replay-state.json'), media_root=self.hub.media.root)
        with patch.object(phone_push, 'notify') as push:
            restore_chat_timeline(replay, reopened)
            push.assert_not_called()
        replay_events = replay.events
        self.assertEqual([(e['text'], e['time']) for e in activity],
                         [(e['text'], e['time']) for e in replay_events if e['kind'] == 'interaction_activity'])
        self.assertFalse(any(e['kind'] == 'interaction_notice' for e in replay_events))
        original = next(e for e in replay_events if e['kind'] == 'user' and e.get('message_id') == 'older')
        self.assertEqual(original.get('reactions'), {'character': '🙂'}, original)
        self.model.assert_not_called()

    def test_lan_read_receipts_cover_only_the_current_unanswered_run(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        self.hub.ready = True
        chat.send('First', message_id='user-first')
        self.model.return_value = ('Another fictional reply', 100, 20, 10)
        chat.send('Second', message_id='user-second')
        for mid, content in [('later-seen', 'Another bubble from Peter.'), ('later-unseen', 'Not yet viewed.')]:
            self.store.append(chat.path, {'role': 'assistant', 'origin': 'reply',
                                          'content': content, 'message_id': mid})
        chat.history, chat.rounds = chat.recent()
        from veil.server.chat_timeline import restore_chat_timeline
        restore_chat_timeline(self.hub, chat)
        by_text = {e['text']: e['message_id'] for e in self.call('/api/events')[1]['events']
                   if e['kind'] == 'assistant'}
        seen = [by_text[s] for s in ('A fictional reply', 'Another fictional reply', 'Another bubble from Peter.')]
        report = {'action': 'read', 'message_ids': [*seen, 'user-first', 'unknown']}
        path = '/api/message/action'
        self.assertEqual(self.call(path, report, token='wrong')[0], 403)
        calls = self.model.call_count
        self.assertEqual(self.call(path, report)[0], 200)
        self.assertEqual(self.call(path, report)[0], 200)
        self.assertEqual(self.model.call_count, calls)
        records = [r for r in self.store.read('test/message-processing.jsonl') if r.get('viewed_message_ids')]
        self.assertEqual([r['viewed_message_ids'] for r in records], [sorted(seen)])

        def marked(prefix='Read by Lan at '):
            return [msg['content'] for msg in self.model.call_args.args[0]
                    if msg['role'] == 'assistant' and f'[{prefix}' in msg['content']]

        reopened = Chat(self.cfg, self.store, Budget(self.store), self.model, output=lambda _: None)
        self.model.return_value = ('A new fictional reply', 100, 20, 10)
        reopened.send('A synthetic wake', autonomy=True, persist_user=False)
        self.assertEqual(len(marked()), 2)
        self.assertIn('Another fictional reply', marked()[0])
        self.assertIn('Another bubble from Peter.', marked()[1])
        self.assertEqual(len(marked('Unread by Lan')), 1)
        self.assertIn('Not yet viewed.', marked('Unread by Lan')[0])

        for i in range(3):
            self.store.append(chat.path, {'role': 'assistant', 'origin': 'reply',
                                          'content': f'New batch {i}', 'message_id': f'new-batch-{i}'})
        reopened.history, reopened.rounds = reopened.recent()
        self.hub.chat = reopened
        reopened.send('Another synthetic wake', autonomy=True, persist_user=False)
        self.assertEqual(len(marked()), 2)
        self.assertEqual(sum('New batch' in text for text in marked('Unread by Lan')), 3)

        self.assertEqual(self.call(path, {'action': 'read', 'message_ids': ['new-batch-1']})[0], 200)
        reopened.send('Third synthetic wake', autonomy=True, persist_user=False)
        self.assertEqual(sum('New batch' in text for text in marked()), 1)
        self.assertEqual(sum('New batch' in text for text in marked('Unread by Lan')), 2)

        reopened.send('Lan replies')
        self.assertEqual(marked() + marked('Unread by Lan'), [])
        reopened.send('Next synthetic wake', autonomy=True, persist_user=False)
        self.assertFalse(any('New batch' in m for m in marked() + marked('Unread by Lan')))

    def test_chat_archive_search_and_together_use_surviving_chat(self):
        from urllib.parse import urlencode

        today = datetime.now().astimezone()
        yesterday = today - timedelta(days=1)
        for role, text, msg_id, stamp in (
            ('user', '一起去邮局', 'lan-1', yesterday),
            ('assistant', '好，我也去', 'answer-1', yesterday),
            ('assistant', '撤回的邮局', 'recalled-1', yesterday),
            ('assistant', '今天只有我发了', 'answer-2', today),
        ):
            self.store.append('test/chat.jsonl', {'role': role, 'content': text, 'time': stamp.isoformat(),
                                                 'message_id': msg_id, 'recalled': msg_id == 'recalled-1',
                                                 'favorite': msg_id in {'lan-1', 'recalled-1'}})
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        search = '/api/chat/search?' + urlencode({'q': '邮局'})
        self.assertEqual(self.call(search, token='wrong')[0], 403)
        self.assertEqual([row['id'] for row in self.call(search)[1]['items']], ['lan-1'])
        around = self.call('/api/chat/search?id=lan-1')[1]['items']
        self.assertEqual([row['id'] for row in around], ['lan-1', 'answer-1', 'answer-2'])
        self.assertEqual([row['sender'] for row in around], ['user', 'assistant', 'assistant'])
        self.assertEqual(self.call('/api/chat/search?id=recalled-1')[0], 404)

        path = '/api/chat/together'
        self.assertIsNone(self.call(path)[1]['days'])
        self.assertEqual(self.call(path, {'since': (today + timedelta(days=1)).date().isoformat()})[0], 400)
        self.assertEqual(self.call(path, {'since': yesterday.date().isoformat()})[0], 200)
        result = self.call(path)[1]
        self.assertEqual((result['days'], result['streak'], result['lit_today']), (2, 1, False))
        self.assertEqual(result['activity'][yesterday.date().isoformat()], 2)
        self.assertEqual(result['keepsakes'], [{'id': 'lan-1', 'text': '一起去邮局'}])
        self.model.assert_not_called()

    def test_context_snapshots_report_readiness_missing_and_real_sent_steps(self):
        from veil.system import request_snapshots
        self.assertEqual(self.call('/api/request-snapshots')[0], 503)
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.assertEqual(self.call('/api/request-snapshots', token='wrong')[0], 403)
        self.assertEqual(self.call('/api/request-snapshots')[1]['items'], [])
        status, missing = self.call('/api/request-snapshot?id=missing')
        self.assertEqual(status, 404)
        self.assertIn('无法还原', missing['error'])
        for index in range(10):
            record = request_snapshots.build([{'role': 'system', 'content': 'fixed'},
                                              {'role': 'user', 'content': str(index)}],
                                             ['system.facts', 'user'], request_id=f'r{index}',
                                             kind='chat', model='fake')
            self.assertTrue(request_snapshots.save(self.store.root, 'test', record))
        self.assertEqual(len(self.call('/api/request-snapshots?limit=10')[1]['items']), 10)
        for index in range(10):
            status, bundle = self.call(f'/api/request-snapshot?id=r{index}')
            self.assertEqual(status, 200)
            record = bundle['steps'][0]
            self.assertTrue(record['sent'])
            self.assertEqual(record['blocks'][-1]['text'], str(index))
            self.assertEqual(record['comparison']['changes'], ['未变', '变化'] if index else ['无上一轮'] * 2)
        preflight = request_snapshots.build([], [], request_id='unsent', kind='chat', model='fake', sent=False)
        request_snapshots.save(self.store.root, 'test', preflight)
        self.assertFalse(self.call('/api/request-snapshot?id=unsent')[1]['steps'][0]['sent'])
        self.assertEqual(self.call('/api/request-snapshots')[1]['items'][0]['steps'], 0)
        self.store.append('test/provider-errors.jsonl', {'request_id': 'unsent', 'type': 'TimeoutError',
                                                       'detail': 'Fictional timeout password=hidden-value'})
        failure = self.call('/api/request-snapshot?id=unsent')[1]['failure']
        self.assertIn('TimeoutError', failure)
        self.assertNotIn('hidden-value', failure)

    def test_life_page_reports_service_not_ready_instead_of_empty_records(self):
        status, body = self.call('/api/life')
        self.assertEqual(status, 503)
        self.assertEqual(body['error'], '服务尚未就绪，请稍后重试。')

    def test_life_page_shares_moods_daily_log_and_tells_lan_when_peter_edits_hers(self):
        # Ticket 385
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        today = datetime.now().astimezone().date().isoformat()
        hers = chat.life_records.write({'kind': 'event', 'title': '体检', 'date': today, 'time': '09:30'}, 'Lan')
        status, body = self.call('/api/life', {'mood': {'date': today, 'emoji': '🥰'}})
        self.assertEqual((status, body['moods']['user']['emoji']), (200, '🥰'))
        self.assertEqual(self.call('/api/life', {'mood': {'date': today, 'emoji': 'hi'}})[0], 400)
        self.assertEqual(self.call('/api/life', {'mood': {'date': today, 'emoji': '🥰'}, 'id': 'x'})[0], 400)
        status, body = self.call('/api/life')
        self.assertEqual(status, 200)
        self.assertEqual(body['moods'][today]['user']['emoji'], '🥰')
        self.assertEqual(body['daily_checks']['started'], today)
        self.assertEqual(body['records'][0]['time'], '09:30')
        self.assertTrue(body['auto_record_enabled'])
        self.assertEqual(self.call('/api/life', {'auto_record': False})[1]['auto_record_enabled'], False)
        self.assertFalse(self.call('/api/life')[1]['auto_record_enabled'])
        self.assertEqual(self.call('/api/life', {'auto_record': 'no'})[0], 400)
        chat.life_records.invoke({'action': 'update', 'id': hers['id'], 'time': '10:00'})
        notices = [e for e in self.hub.events if e['kind'] == 'notice' and e.get('life_id') == hers['id']]
        self.assertEqual(len(notices), 1)
        self.assertIn('09:30 体检 →', notices[0]['text'])
        status, body = self.call('/api/life', {'find': hers['id']})
        self.assertEqual((status, body['found'], body['record']['time']), (200, True, '10:00'))
        self.assertEqual(self.call('/api/life', {'find': 'nope'})[1]['found'], False)
        self.assertEqual(self.call('/api/life', {'find': hers['id'], 'id': 'x'})[0], 400)

    def test_shared_deadline_from_life_page_and_chat_without_reminders(self):
        from datetime import timedelta
        from tests.test_tools import ToolLoopTests
        from veil.core.agent_types import now

        fixture = ToolLoopTests()
        cfg = replace(self.cfg, id='peter', provider={**self.cfg.provider, 'max_input_tokens': 32000},
                      tools={'enabled': True, 'max_steps': 8})
        files = FilesystemTools(self.store.root.parent, cfg, self.store)
        chat = Chat(cfg, self.store, Budget(self.store), self.model, tools=files, output=self.hub.output)
        self.hub.chat = chat
        today = datetime.fromisoformat(now()).date()
        date_at = lambda days: (today + timedelta(days=days)).isoformat()
        status, result = self.call('/api/life', {'kind': 'deadline', 'title': 'Draft due', 'date': date_at(20)})
        self.assertEqual(status, 200)
        self.assertFalse(result['record']['remind'])

        def model(messages, **kwargs):
            receipts = [json.loads(m['content']) for m in messages if m['role'] == 'tool']
            if not receipts:
                tool = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == 'life_record')
                self.assertIn('deadline', tool['parameters']['properties']['kind']['enum'])
                self.assertNotIn('Draft due', str(messages))
                args = {'action': 'list', 'kind': 'deadline'}
            elif len(receipts) == 1:
                record, = receipts[0]
                self.assertEqual((record['title'], record['days_left']), ('Draft due', 20))
                args = {'action': 'update', 'id': record['id'], 'date': date_at(21)}
            elif len(receipts) == 2:
                self.assertEqual(receipts[-1]['date'], date_at(21))
                args = {'action': 'create', 'kind': 'deadline', 'title': 'Dispose of opened bottle', 'date': date_at(15)}
            else:
                self.assertEqual(receipts[-1]['kind'], 'deadline')
                self.assertFalse(receipts[-1]['remind'])
                return fixture.message([], 'Saved both dates.'), 100, 20, 0
            return fixture.message([fixture.tool_call('life_record', json.dumps(args), str(len(receipts)))]), 100, 20, 0

        self.model.side_effect = model
        chat.send('Read the draft deadline, move it by one day, and mark disposal in 15 days.')
        self.assertEqual(self.model.call_count, 4)
        rows = self.call('/api/life')[1]['records']
        self.assertEqual({r['title']: r['date'] for r in rows},
                         {'Draft due': date_at(21), 'Dispose of opened bottle': date_at(15)})
        self.assertIsNone(chat.life_records.claim_due_reminder(at=datetime.fromisoformat(now()) + timedelta(days=22)))

    def test_life_page_period_and_sticky_replies_through_real_chat_tools(self):
        from tests.test_tools import ToolLoopTests

        fixture = ToolLoopTests()
        cfg = replace(self.cfg, id='peter', provider={**self.cfg.provider, 'max_input_tokens': 32000},
                      tools={'enabled': True, 'max_steps': 8})
        files = FilesystemTools(self.store.root.parent, cfg, self.store)
        chat = Chat(cfg, self.store, Budget(self.store), self.model, tools=files, output=self.hub.output)
        self.hub.chat = chat
        period = {'start': '2025-12-31', 'end': None}
        self.assertEqual(self.call('/api/life', {'period': {'previous': None, **period}}),
                         (200, {'periods': [period]}))
        self.assertEqual(self.call('/api/life', {'period': {'previous': None, 'start': '2026-01-01', 'end': None}})[0], 400)
        period['end'] = '2026-01-03'
        self.assertEqual(self.call('/api/life', {'period': {'previous': period['start'], **period}}),
                         (200, {'periods': [period]}))
        self.assertEqual(self.call('/api/life', {'kind': 'sticky', 'content': 'A message on the fridge'})[0], 200)
        payload = self.call('/api/life')[1]
        self.assertEqual(payload['periods'], [period])
        self.assertEqual(payload['records'][0]['content'], 'A message on the fridge')

        def call(args, key):
            return fixture.tool_call('life_record', json.dumps(args), key)

        def model(messages, **kwargs):
            responses = [str(m.get('content', '')) for m in messages if m.get('role') == 'tool']
            if not responses:
                self.assertNotIn(period['start'], str(messages))
                self.assertNotIn('A message on the fridge', str(messages))
                tool = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == 'life_record')
                self.assertIn('sticky', tool['parameters']['properties']['kind']['enum'])
                self.assertIn('reply', tool['parameters']['properties']['action']['enum'])
                self.assertIn('period', tool['parameters']['properties']['kind']['enum'])
                calls = [call({'action': 'list', 'kind': 'sticky'}, 'wall'),
                         call({'action': 'list', 'kind': 'period'}, 'period')]
            elif len(responses) == 2:
                self.assertIn(period, json.loads(next(r for r in responses if period['start'] in r)))
                notes = json.loads(next(r for r in responses if 'A message on the fridge' in r))
                self.assertEqual(len(notes), 1)
                calls = [call({'action': 'reply', 'id': notes[0]['id'], 'content': 'I found your note.'}, 'reply')]
            else:
                self.assertTrue(any('I found your note.' in r for r in responses))
                calls = []
            return fixture.message(calls, None if calls else 'Done.'), 100, 20, 0

        self.model.side_effect = model
        chat.send('Read my calendar and leave a reply on the sticky note.')
        self.assertEqual(self.model.call_count, 3)
        payload = self.call('/api/life')[1]
        sticky, = payload['records']
        self.assertEqual(sticky['replies'][0]['content'], 'I found your note.')
        self.assertEqual(payload['periods'], [period])
        self.assertFalse(any(e['kind'] == 'notice' for e in self.hub.events))
        self.assertEqual(self.call('/api/life', {'period': {'previous': period['start'], 'delete': True}}),
                         (200, {'periods': []}))
        self.assertEqual(self.call('/api/life')[1]['records'][0]['replies'], sticky['replies'])

        reply_id = sticky['replies'][0]['id']
        archived = {'content': 'Old reply without an ID.', 'at': '2025-12-31T12:00:00+00:00'}
        rows = chat.life_records.read()
        rows[0]['replies'].insert(0, archived)
        chat.life_records._save(rows)

        def withdraw(messages, **kwargs):
            responses = [str(m.get('content', '')) for m in messages if m.get('role') == 'tool']
            actions = next(t['function']['parameters']['properties']['action']['enum']
                           for t in kwargs['tools'] if t['function']['name'] == 'life_record')
            self.assertIn('delete_reply', actions)
            if not responses:
                calls = [call({'action': 'list', 'kind': 'sticky'}, 'read-wall')]
            elif len(responses) == 1:
                note, = json.loads(responses[0])
                self.assertEqual([r['id'] for r in note['replies']], ['legacy-0', reply_id])
                calls = [call({'action': 'delete_reply', 'id': note['id'], 'reply_id': reply_id}, 'withdraw')]
            else:
                self.assertEqual(responses[-1], 'Withdrawn.')
                calls = []
            return fixture.message(calls, None if calls else 'Done.'), 100, 20, 0

        self.model.side_effect = withdraw
        chat.send('Withdraw only the newer reply.')
        visible, = self.call('/api/life')[1]['records']
        self.assertEqual(visible['content'], 'A message on the fridge')
        self.assertEqual(visible['replies'], [{**archived, 'id': 'legacy-0'}])
        kept = chat.life_records.read()[0]['replies']
        self.assertEqual(kept[1]['content'], 'I found your note.')
        self.assertTrue(kept[1]['removed_at'])
        # The old reply is addressable too, while the parent remains owner-controlled.
        self.assertEqual(chat.life_records.invoke({'action': 'delete_reply', 'id': sticky['id'],
                                                   'reply_id': 'legacy-0'})[0], 'Withdrawn.')
        self.assertEqual(self.call('/api/life')[1]['records'][0]['replies'], [])

    def test_health_does_not_wait_for_chat_snapshot_and_requires_token(self):
        self.hub.ready = True
        with patch.object(self.hub, 'snapshot', side_effect=AssertionError('snapshot should not run')):
            status, body = self.call('/api/health')
            self.assertEqual(status, 200)
            self.assertEqual(body, {'name': 'Test', 'character_name': 'Test', 'user_name': '用户', 'ready': True, 'stopped': False})
            self.assertEqual(self.call('/api/health', token='wrong')[0], 403)

    def test_slow_status_does_not_lock_chat_events(self):
        entered, release, published = threading.Event(), threading.Event(), threading.Event()
        def slow_status():
            entered.set()
            release.wait(5)
            return {}
        self.hub.glance = SimpleNamespace(status=slow_status)
        snapshot = threading.Thread(target=self.hub.snapshot, args=(0,))
        snapshot.start()
        try:
            self.assertTrue(entered.wait(2))
            publisher = threading.Thread(target=lambda: (self.hub.push('notice', 'test'), published.set()))
            publisher.start()
            self.assertTrue(published.wait(1), 'slow status blocked chat event publication')
        finally:
            release.set()
            snapshot.join(5)
            if 'publisher' in locals():
                publisher.join(5)

    def test_model_request_does_not_block_chat_poll_or_lose_model_refresh(self):
        models = SimpleNamespace(lock=threading.RLock(), env_lock=threading.RLock())
        cfg = SimpleNamespace(id='test', models=models)
        tool_schemas = Mock(side_effect=AssertionError('the polling thread must not build the tool list'))
        def capabilities():
            with models.lock:
                return 'fresh capabilities'
        self.hub.chat = SimpleNamespace(cfg=cfg, store=self.store, short_term_notes=None,
                                        tool_schemas=tool_schemas,
                                        tool_inventory_snapshot={'rows': [{'name': 'listed', 'tool': 'listed'}]})
        self.hub.busy = False
        self.hub.ready = True
        self.hub._current_capabilities_cache = 'cached capabilities'
        self.hub.current_capabilities = capabilities
        refresh = Mock()
        self.hub.refresh_models = refresh
        held, release = threading.Event(), threading.Event()
        def request_in_progress():
            with models.env_lock, models.lock:
                held.set()
                release.wait(10)
        request = threading.Thread(target=request_in_progress)
        request.start()
        try:
            self.assertTrue(held.wait(2))
            started = time.monotonic()
            status, body = self.call('/api/events?after=0')
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(status, 200)
            self.assertEqual([row['name'] for row in body['live_context']['tool_inventory']['rows']], ['listed'])
            tool_schemas.assert_not_called()
            self.assertEqual(body['current_capabilities'], 'cached capabilities')
            refresh.assert_not_called()
        finally:
            release.set()
            request.join(5)
        status, body = self.call('/api/events?after=1')
        self.assertEqual(status, 200)
        self.assertEqual(body['current_capabilities'], 'fresh capabilities')
        refresh.assert_called_once_with(reload=True)

    def test_lab_attachment_survives_restart_and_is_served_as_safe_content(self):
        raw = b'<html><script>window.bad=true</script><body>game</body></html>'
        attachment = self.hub.media.save_attachment({'name': 'game.html', 'suffix': '.html',
            'mime': 'text/html', 'view': 'html', 'size': len(raw), 'data': raw})
        self.assertTrue(attachment)
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'reopen-state.json'),
                       media_root=self.store.root / 'test' / 'media')
        self.assertEqual(reopened.media.read_attachment(attachment['id']), (attachment, raw))
        self.assertEqual(self.call(f"/api/attachment?id={attachment['id']}")[1]['attachment'], attachment)
        self.assertEqual(self.call(f"/api/attachment-text?id={attachment['id']}")[0], 415)

        request = urllib.request.Request(
            f'http://127.0.0.1:{self.port}/media/{attachment["id"]}?t={TOKEN}')
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read()
            self.assertEqual(response.headers['Content-Type'], 'application/octet-stream')
            self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
            self.assertEqual(response.headers['Content-Disposition'],
                             f'attachment; filename="{attachment["filename"]}"')
        self.assertEqual(body, raw)

    def test_lab_text_attachment_is_served_as_plain_text(self):
        raw = b'<script>this is only text</script>'
        attachment = self.hub.media.save_attachment({'name': 'notes.txt', 'suffix': '.txt',
            'mime': 'text/plain', 'view': 'text', 'size': len(raw), 'data': raw})
        self.assertTrue(attachment)
        self.assertEqual(self.call(f"/api/attachment-text?id={attachment['id']}")[1]['text'],
                         raw.decode('utf-8'))
        request = urllib.request.Request(
            f'http://127.0.0.1:{self.port}/media/{attachment["id"]}?t={TOKEN}')
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.headers['Content-Type'], 'text/plain; charset=utf-8')
            self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')

    def _run_one_chat_input(self, chat):
        from veil.server.web_agent import ChatAction
        queued = self.hub.inbox.get_nowait()
        received = queued if isinstance(queued, ChatAction) else self.hub._chat_batch(queued)
        steps = iter((received, '/quit'))
        chat.life_records.set_auto_record_enabled(False)  # This fixture scripts only the conversation model.
        run_chat(chat, input_fn=lambda _: next(steps), output=self.hub.output,
                 start_notes=False, drop=lambda: 0)
        self.hub.busy = False  # serve_chat's loop normally owns this flag

    def test_host_ready_bootstrap_delivers_html_to_the_mobile_preview(self):
        from tests.test_free_reply import _text_message, _tool_message
        from tests.test_mobile_lan import KEY, serve
        from veil.autonomy.autonomy import AutonomyController
        from veil.server.mobile_gateway import create_server

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 8},
                      provider={**self.cfg.provider, 'max_input_tokens': 32000})
        root = self.store.root.parent
        files = FilesystemTools(root, cfg, self.store)
        self.addCleanup(files.__exit__)
        self.assertTrue(files.host_ready)
        raw = b'<html><body>A real fixture page</body></html>'
        (files.lab / 'proof.html').write_bytes(raw)
        offered = []

        def model(_messages, **kwargs):
            if len(offered) == 2:
                return _text_message('Decision: act\nReason: the page was sent.\nFocus: fixture\nNext step: wait.'), 100, 20, 0
            schema = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == 'send_message')
            offered.append(schema['parameters']['properties'])
            self.assertTrue({'file', 'capture_ref'} <= offered[-1].keys())
            return _tool_message(('file', 'send_message',
                                  {'text': 'Made you a page', 'file': 'lab/proof.html', 'done': True})), 100, 20, 0

        chat = Chat(cfg, self.store, Budget(self.store), model, tools=files, output=self.hub.output)
        self.addCleanup(chat.mcp_services.close)
        with patch('veil.server.web_agent.run_chat'), patch.object(self.hub, 'request_stop'):
            serve_chat(chat, self.hub)
        self.assertEqual(self.call('/api/send', {'text': 'Send the page as an attachment'})[0], 200)
        self._run_one_chat_input(chat)

        self.hub.activity.set(True)
        wake = AutonomyController(chat, self.hub)
        wake.run()
        self.assertEqual(len(offered), 2)
        timeline = self.call('/api/events?after=0')[1]['events']
        sent = [event['attachments'][0] for event in timeline if event.get('attachments')]
        self.assertEqual(len(sent), 2)
        for attachment in sent:
            self.assertEqual(attachment['name'], 'proof.html')
            self.assertEqual(self.hub.media.read_attachment(attachment['id'])[1], raw)

        (root / 'web_service.json').write_text(json.dumps({'port': self.port, 'token': TOKEN}), encoding='utf-8')
        gateway = create_server('127.0.0.1', 0, '127.0.0.0/24', root, KEY, 'fixture')
        with serve(gateway) as phone_port:
            url = f'http://127.0.0.1:{phone_port}/mobile-preview/{sent[-1]["filename"]}?t={KEY}'
            with urllib.request.urlopen(url, timeout=5) as preview:
                self.assertIn('sandbox allow-scripts', preview.headers['Content-Security-Policy'])
                self.assertEqual(preview.read(), raw)

    def test_quote_file_and_regeneration_round_trip(self):
        from veil.chat.attachment_utils import inspect_attachment
        from tests.test_free_reply import _text_message, _tool_message

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 8})
        requests = []

        def model(messages, **kwargs):
            requests.append(str(messages))
            if len(requests) == 1:
                quote = next(m['content'] for m in messages if str(m.get('content', '')).startswith(
                    'Current user message IDs'))
                target = quote.split('): ', 1)[1]
                self.assertIn('Fictional original', str(messages[-1]['content']))
                tool = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == 'send_message')
                self.assertIn('reply_to', tool['parameters']['properties'])
                return _tool_message(('file', 'send_message',
                                      {'text':'Old reply unique phrase.', 'file':'lab/proof.html',
                                       'reply_to':target,'done':True})), 100, 20, 0
            if len(requests) == 2:
                return _tool_message(('silent', 'stay_silent', {})), 100, 20, 0
            return _text_message('Fresh reply.'), 100, 20, 0

        chat = Chat(cfg, self.store, Budget(self.store), model, output=self.hub.output)
        self.hub.chat = chat
        from veil.server.chat_timeline import restore_chat_timeline
        with patch('veil.server.web_agent.run_chat'), patch.object(self.hub, 'request_stop'):
            serve_chat(chat, self.hub)
        raw = b'<html><body>Fictional</body></html>'
        chat.attachment_reader = lambda _: {**inspect_attachment('proof.html',raw), 'data':raw}
        chat.attachment_saver = self.hub.media.save_attachment
        self.assertEqual(self.call('/api/send', {'text':'Fictional original'})[0], 200)
        self._run_one_chat_input(chat)
        events = self.call('/api/events?after=0')[1]['events']
        original = next(e for e in events if e['kind']=='user')
        reply = next((e for e in events if e.get('attachments')), None)
        self.assertIsNotNone(reply, [(e['kind'], e['text']) for e in events])
        self.assertEqual((reply['reply_to'], reply['quote_text']), (original['message_id'], 'Fictional original'))
        path = self.hub.media.root / reply['attachments'][0]['filename']
        self.assertTrue(path.is_file())
        reopened = Chat(cfg, self.store, Budget(self.store), model)
        self.assertTrue(any('Sent files: ["proof.html"]' in str(m['content']) for m in reopened.history))
        replay = Hub('Test', ActivityState(self.store.root / 'test/replay-state.json'), media_root=self.hub.media.root)
        restore_chat_timeline(replay, reopened)
        self.assertEqual(next(e for e in replay.events if e.get('attachments'))['reply_to'], original['message_id'])
        receipt = {'role':'assistant', 'content':'Fictional page really printed.',
                   'message_id':'printed', 'request_id':reply['request_id'], 'print_receipt':True}
        self.store.append(chat.path, receipt)
        chat.history, chat.rounds = chat.recent()
        self.assertEqual(self.call('/api/message/action', {'action':'regenerate','message_id':reply['message_id']})[0], 200)
        self._run_one_chat_input(chat)
        self.assertTrue(path.is_file(), 'a regeneration that sends no replacement must keep the old file')
        self.store.append(chat.path, {**receipt, 'message_id':'printed-during-retry',
                                      'request_id':'retry-receipt', 'content':'Fictional retry receipt.'})
        chat.history, chat.rounds = chat.recent()
        self.assertTrue(any(r.get('message_id')==reply['message_id'] for r in self.store.read(chat.path)))
        self.assertEqual(self.call('/api/message/action', {'action':'regenerate','message_id':reply['message_id']})[0], 200)
        self._run_one_chat_input(chat)
        self.assertIn('Fictional original', requests[2])
        self.assertNotIn('Old reply unique phrase.', requests[1])
        self.assertNotIn('proof.html', requests[1])
        self.assertIn('Fictional page really printed.', requests[1])
        self.assertTrue(any(row.get('message_id')=='printed' for row in self.store.read(chat.path)))
        self.assertFalse(path.exists())
        latest = self.call('/api/events?after=0')[1]['events']
        self.assertTrue(any(e['kind']=='message_removed' and e['message_id']==reply['message_id'] for e in latest))
        self.assertEqual(self.call('/api/message/action', {'action':'delete','message_id':original['message_id']})[0], 200)
        replayed = next(e for e in self.call('/api/events?after=0')[1]['events'] if e.get('reply_to'))
        self.assertIsNone(replayed['quote_text'], 'deleted source must not survive in the replay buffer')

    def test_seven_withdrawals_report_success_only_when_they_land(self):
        from tests.test_free_reply import _text_message, _tool_message

        cfg = replace(self.cfg, tools={'enabled': True,'max_steps': 8})
        seen = []

        def model(messages, **kwargs):
            seen.append(str(messages))
            if len(seen) == 1:
                return _text_message('\n'.join(f'Fictional bubble {i}.' for i in range(7))), 100, 20, 0
            if len(seen) == 2:
                candidates = next(m['content'] for m in messages if str(m.get('content', '')).startswith('Internal recall candidates'))
                ids = [line.split(': ',1)[0].removeprefix('- message_id=') for line in candidates.splitlines()
                       if line.startswith('- message_id=')]
                self.assertEqual(len(ids), 7)
                return _tool_message(*( (f'recall-{i}','recall_message',{'message_id':mid}) for i,mid in enumerate(ids))), 100, 20, 0
            results = [m['content'] for m in messages if m['role']=='tool']
            if len(seen) == 3:
                self.assertEqual(len(results),7)
                self.assertTrue(all('Message withdrawn.' in str(r) for r in results))
            return _text_message('Done.'), 100, 20, 0

        chat = Chat(cfg, self.store, Budget(self.store), model, output=self.hub.output)
        self.hub.chat = chat
        with patch('veil.server.web_agent.run_chat'), patch.object(self.hub, 'request_stop'):
            serve_chat(chat, self.hub)
        for text in ('Send a few messages', 'Take those back', 'What just happened?'):
            self.assertEqual(self.call('/api/send', {'text':text})[0],200)
            self._run_one_chat_input(chat)
        events = self.call('/api/events?after=0')[1]['events']
        self.assertEqual(sum(e['kind']=='message_recalled' for e in events),7)
        self.assertNotIn('Fictional bubble', seen[-1])
        self.assertEqual(sum(bool(r.get('recalled')) for r in self.store.read(chat.path)),7)
        from veil.server.chat_timeline import restore_chat_timeline
        replay = Hub('Test', ActivityState(self.store.root / 'test/replay-state.json'))
        restore_chat_timeline(replay, chat)
        self.assertEqual(sum(e.get('recalled') is True for e in replay.events), 7)

    def test_tool_can_withdraw_its_own_new_messages_before_the_turn_ends(self):
        from tests.test_free_reply import _text_message, _tool_message

        cfg = replace(self.cfg, tools={'enabled': True,'max_steps': 8})

        def model(messages, **kwargs):
            results = [str(m['content']) for m in messages if m['role']=='tool']
            if not results:
                return _tool_message(('first','send_message',{'text':'Fictional first bubble.\nFictional second bubble.','done':False})),100,20,0
            if len(results)==1:
                ids = results[0].split('message_ids=',1)[1].split()[0].split(',')
                self.assertEqual(len(ids), 2)
                return _tool_message(*[(f'withdraw-{i}','recall_message',{'message_id':mid})
                                       for i,mid in enumerate(ids)]),100,20,0
            self.assertTrue(all('Message withdrawn.' in result for result in results[-2:]))
            return _text_message('Done.'),100,20,0

        chat = Chat(cfg, self.store, Budget(self.store), model, output=self.hub.output)
        self.hub.chat = chat
        with patch('veil.server.web_agent.run_chat'), patch.object(self.hub, 'request_stop'):
            serve_chat(chat, self.hub)
        self.assertEqual(self.call('/api/send', {'text':'Test the bubble.'})[0],200)
        self._run_one_chat_input(chat)
        withdrawn = [r for r in self.store.read(chat.path) if r.get('recalled')]
        self.assertEqual([row['content'] for row in withdrawn], ['[Message recalled]'] * 2)
        self.assertEqual({e['message_id'] for e in self.hub.events if e['kind']=='message_recalled'},
                         {row['message_id'] for row in withdrawn})

    def test_chat_history_replays_the_same_attachment_after_restart(self):
        raw = b'The first poem version.'
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model,
                    output=self.hub.output)
        chat.attachment_reader = lambda path: {'name': 'poem.txt', 'suffix': '.txt',
            'mime': 'text/plain', 'view': 'text', 'size': len(raw), 'data': raw}
        chat.attachment_saver = self.hub.media.save_attachment
        chat.attachment_discarder = self.hub._remove_unreferenced_media
        result, state, _ = chat.send_message(json.dumps({'text': 'A poem for you.',
                                                         'file': 'lab/poem.txt'}),
                                             'attachment-restart')
        self.assertEqual((result, state), ('Sent.', '成功'))
        original = self.store.read('test/chat.jsonl')[0]['attachments'][0]
        self.assertEqual((self.hub.media.root / original['filename']).read_bytes(), raw)

        reopened_hub = Hub('Test', ActivityState(self.store.root / 'test' / 'reopen-state.json'),
                           media_root=self.store.root / 'test' / 'media')
        reopened_chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        with patch('veil.server.web_agent.run_chat'):
            serve_chat(reopened_chat, reopened_hub)
        replayed = next(event for event in reopened_hub.events if event['kind'] == 'assistant')

        self.assertEqual(replayed['attachments'], [original])
        self.assertEqual(reopened_hub.media.read_attachment(original['id']), (original, raw))

    def test_delete_and_recall_chat_actions_clean_attachment_snapshots(self):
        raw = b'Fictional attachment data.'
        deleted = self.hub.media.save_attachment({'name': 'deleted.txt', 'suffix': '.txt',
            'mime': 'text/plain', 'view': 'text', 'size': len(raw), 'data': raw})
        recalled = self.hub.media.save_attachment({'name': 'recalled.txt', 'suffix': '.txt',
            'mime': 'text/plain', 'view': 'text', 'size': len(raw), 'data': raw})
        stamp = datetime.now(timezone.utc).isoformat()
        self.store.append('test/chat.jsonl', {
            'role': 'assistant', 'content': 'Here is the deleted file.', 'time': stamp,
            'request_id': 'deleted-request', 'message_id': 'deleted-message',
            'attachments': [deleted],
        })
        self.store.append('test/chat.jsonl', {
            'role': 'user', 'content': 'Please retract this file.', 'time': stamp,
            'request_id': 'recalled-request', 'message_id': 'recalled-message',
            'attachments': [recalled],
        })
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.busy = False
        with patch('veil.server.web_agent.run_chat'), patch.object(self.hub, 'request_stop'):
            serve_chat(chat, self.hub)

        self.assertEqual(message_action(self.hub, 'delete', message_id='deleted-message'), '消息已删除。')
        self.assertNotIn(deleted['id'], self.hub.media.index)
        self.assertFalse((self.hub.media.root / deleted['filename']).exists())

        self.assertEqual(message_action(self.hub, 'recall', message_id='recalled-message'), '消息已撤回。')
        recalled_row = next(row for row in self.store.read('test/chat.jsonl')
                            if row.get('message_id') == 'recalled-message')
        self.assertEqual(recalled_row['attachments'], [])
        self.assertNotIn(recalled['id'], self.hub.media.index)
        self.assertFalse((self.hub.media.root / recalled['filename']).exists())

    def test_edit_and_favorite_actions_update_row_and_publish_event(self):
        stamp = datetime.now(timezone.utc).isoformat()
        self.store.append('test/chat.jsonl', {
            'role': 'assistant', 'content': 'Original reply.', 'time': stamp,
            'request_id': 'edit-request', 'message_id': 'edit-message'})
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.busy = False
        with patch('veil.server.web_agent.run_chat'), patch.object(self.hub, 'request_stop'):
            serve_chat(chat, self.hub)
        self.hub.busy = False
        self.assertEqual(message_action(self.hub, 'edit', message_id='edit-message', content='Edited reply.'), '消息已更新。')
        event = [e for e in self.hub.events if e['kind'] == 'message_updated'][-1]
        self.assertEqual((event['message_id'], event['text'], event.get('edited')), ('edit-message', 'Edited reply.', True))
        self.assertEqual(message_action(self.hub, 'favorite', message_id='edit-message', favorite=True), '已收藏消息。')
        favorite_event = [e for e in self.hub.events if e['kind'] == 'message_updated'][-1]
        self.assertNotIn('edited', favorite_event)
        row = next(r for r in self.store.read('test/chat.jsonl') if r.get('message_id') == 'edit-message')
        self.assertEqual((row['content'], row['favorite']), ('Edited reply.', True))

    def test_voice_transport_errors_keep_their_real_category(self):
        cases = (
            (urllib.error.URLError(socket.gaierror(11001, 'getaddrinfo failed')), 'dns', 'gaierror'),
            (urllib.error.URLError(ssl.SSLCertVerificationError(1, 'certificate verify failed')),
             'tls_certificate', 'SSLCertVerificationError'),
            (urllib.error.URLError(ssl.SSLError('TLS handshake failed')), 'tls', 'SSLError'),
            (urllib.error.URLError(OSError('proxy tunnel failed')), 'proxy', 'OSError'),
            (urllib.error.URLError(TimeoutError('timed out')), 'timeout', 'TimeoutError'),
            (urllib.error.URLError(ConnectionRefusedError(10061, 'refused')),
             'connection_refused', 'ConnectionRefusedError'),
            (urllib.error.URLError(OSError('socket reset')), 'socket', 'OSError'),
        )
        for exc, expected_category, expected_type in cases:
            with self.subTest(expected_category=expected_category):
                category, reason = voice_transport_category(exc)
                self.assertEqual(category, expected_category)
                self.assertEqual(type(reason).__name__, expected_type)
        with patch('veil.chat.voice_output.getproxies', return_value={'https': 'http://fictional-proxy.invalid:8080'}):
            category, reason = voice_transport_category(urllib.error.URLError(socket.gaierror(11001, 'lookup failed')))
        self.assertEqual(category, 'proxy')
        self.assertEqual(type(reason).__name__, 'gaierror')

    def test_dictation_hides_sensevoice_language_and_emotion_markers(self):
        self.assertEqual(clean_voice_transcript('<|zh|>你好😊<|NEUTRAL|>'), '你好')
        self.assertEqual(clean_voice_transcript('<|en|>hello there😮'), 'hello there')
        self.assertEqual(clean_voice_transcript('<|zh|>普通语音😞'), '普通语音')
        self.assertEqual(clean_voice_transcript('😀 你好😞'), '你好')
        self.assertEqual(clean_voice_transcript('Wait 😊 until the end 🐱'),
                         'Wait 😊 until the end 🐱')

    def test_sensevoice_voice_response_does_not_append_emotion_emoji(self):
        class Response:
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self): return '{"text":"Recognized words😞"}'.encode()
        with patch('dotenv.dotenv_values', return_value={'EMBED_API_KEY': 'fictional'}), patch(
                'veil.chat.voice_output.urlopen', return_value=Response()):
            transcript, error = transcribe_voice(self.hub.config_root, b'fictional audio', 'audio/wav', 'dictation')
        self.assertEqual((transcript, error), ('Recognized words', None))

    def test_new_conversation_emits_reset_event(self):
        self.hub.output('新对话已开始；这是普通通知里的引文。')
        self.assertEqual(self.hub.snapshot(0)['events'][-1]['kind'], 'notice')
        self.hub.output('请求失败只是普通通知里的引文。')
        self.assertEqual(self.hub.snapshot(0)['events'][-1]['kind'], 'notice')
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        self.assertEqual(self.call('/api/send', {'text':'/new'})[0], 200)
        self._run_one_chat_input(chat)
        event = self.hub.snapshot(0)['events'][-1]
        self.assertEqual(event['kind'], 'reset')
        self.assertIn('旧聊天保留', event['text'])

    def test_trace_lines_become_trace_events_not_notices(self):
        from veil.tools.tools_agent import TraceLine
        self.hub.output(TraceLine('先想想', 'thought', 'req-1', 3.2))
        self.hub.output(TraceLine('🔧 Peter 用了 web_search：x（成功）', 'tool', 'req-1', 4.0))
        events = self.hub.snapshot(0)['events'][-2:]
        self.assertEqual([(e['kind'], e['trace'], e['request_id']) for e in events],
                         [('trace', 'thought', 'req-1'), ('trace', 'tool', 'req-1')])
        self.assertEqual(events[1]['elapsed'], 4.0)

    def test_memory_read_endpoint_is_authenticated_and_read_only(self):
        calls = []

        class FixtureMemoryTools:
            def invoke(self, name, args):
                calls.append((name, args))
                if name == 'memory_read':
                    return json.dumps({'memory_id': args['memory_id'], 'offset': args['offset'],
                                       'text': 'Fictional exact memory text', 'next_offset': None,
                                       'version': 'a' * 64}), '成功', 'Fictional memory'
                raise AssertionError('unexpected memory tool')

        self.hub.memory_tools = FixtureMemoryTools()
        self.assertEqual(self.call('/api/memory/read?id=fixture-id', token='wrong')[0], 403)
        status, memory = self.call('/api/memory/read?id=fixture-id&offset=0&version=' + ('a' * 64))
        self.assertEqual(status, 200)
        self.assertEqual(memory['text'], 'Fictional exact memory text')
        self.assertEqual(calls, [('memory_read', {'memory_id': 'fixture-id', 'offset': 0,
                                                  'version': 'a' * 64})])

    def test_event_timeline_endpoints_are_routed_and_authenticated(self):
        """Ticket 425: the memory page's 经历 tab calls these two GET routes; they must reach _get_memory."""
        class FixtureEvents:
            def visible_events(self):
                return [{'event_id': 'V01', 'title': 'Fictional event', 'status': 'open',
                         'first_at': '', 'last_at': '', 'stage_count': 1, 'confidence': 1.0,
                         'story_pending': False, 'dirty': False, 'pending_review': False,
                         'story_source': 'final-import', 'first_at_known': False,
                         'last_at_known': False}]

            def detail(self, event_id):
                if event_id != 'V01':
                    return None
                return {'event_id': 'V01', 'title': 'Fictional event', 'story': 'Fictional story.'}

        class FixtureMemoryTools:
            events = FixtureEvents()

        self.hub.memory_tools = FixtureMemoryTools()
        self.assertEqual(self.call('/api/memory/events', token='wrong')[0], 403)
        status, listing = self.call('/api/memory/events')
        self.assertEqual(status, 200)
        self.assertEqual((listing['count'], listing['items'][0]['event_id']), (1, 'V01'))
        status, detail = self.call('/api/memory/event?id=V01')
        self.assertEqual(status, 200)
        self.assertEqual(detail['story'], 'Fictional story.')
        self.assertEqual(self.call('/api/memory/event?id=V99')[0], 404)
        self.assertEqual(self.call('/api/memory/event'), (404, {'error': '没有这段经历。'}))
        self.hub.memory_tools.events = None
        self.assertEqual(self.call('/api/memory/events'), (200, {'items': [], 'count': 0}))
        self.assertEqual(self.call('/api/memory/event?id=V01'), (404, {'error': '没有这段经历。'}))

    def test_memory_get_routes_keep_authentication_and_unavailable_responses(self):
        paths = ('library', 'read', 'events', 'event')
        for name in paths:
            path = '/api/memory/' + name
            for headers, error in (({'token': 'wrong'}, 'token'),
                                   ({'host': 'example.invalid'}, 'host'),
                                   ({'origin': 'https://example.invalid'}, 'origin')):
                with self.subTest(path=path, headers=headers):
                    self.assertEqual(self.call(path, **headers), (403, {'error': error}))
            if name != 'library':
                self.assertEqual(self.call(path), (404, {'error': 'Memory is not available.'}))
            else:
                self.assertEqual(self.call(path),
                                 (200, {'items': [], 'total': 0, 'filtered': 0, 'source': 'unavailable'}))
        self.assertEqual(self.call('/api/memory/not-a-route', token='wrong')[0], 404)

    def test_memory_tool_http_errors_and_query_defaults(self):
        tools = Mock()
        self.hub.memory_tools = tools
        path = '/api/memory/read'
        for state, status in (('被拒绝', 404), ('失败', 503)):
            tools.invoke.return_value = ('fixture error', state, '')
            self.assertEqual(self.call(path), (status, {'error': 'fixture error'}))
        for rendered in ('not json', None):
            tools.invoke.return_value = (rendered, '成功', '')
            self.assertEqual(self.call(path),
                             (503, {'error': 'Brain memory could not be read right now.'}))
        tools.invoke.reset_mock()
        self.assertEqual(self.call('/api/memory/read?offset=bad'),
                         (400, {'error': 'Invalid memory offset.'}))
        tools.invoke.assert_not_called()
        tools.invoke.return_value = ('{}', '成功', '')
        for query, args in (
                ('', {'memory_id': '', 'offset': 0}),
                ('?id=first&id=second&offset=-2&version=v1&version=v2',
                 {'memory_id': 'first', 'offset': -2, 'version': 'v1'}),
                ('?id=&offset=&version=', {'memory_id': '', 'offset': 0})):
            self.assertEqual(self.call('/api/memory/read' + query), (200, {}))
            tools.invoke.assert_called_with('memory_read', args)

    def test_memory_library_http_reads_fixture_db_without_memory_tools(self):
        from tests.test_p4_p5_brain_routes import _build_fixture_db
        db = self.store.root / 'test' / 'brain.db'
        _build_fixture_db(db)
        self.hub.chat = SimpleNamespace(memory=SimpleNamespace(brain_authority=SimpleNamespace(db_path=db)))
        before = db.read_bytes()
        status, data = self.call('/api/memory/library?q=%E6%97%A7%E4%B9%A6%E5%BA%97&status=locked')
        self.assertEqual(status, 200)
        self.assertEqual(data['filtered'], 1)
        self.assertEqual(data['items'][0]['memory_id'], 'm1')
        status, data = self.call('/api/memory/library?limit=bad&offset=bad')
        self.assertEqual(status, 200)
        self.assertEqual(len(data['items']), 1)
        status, data = self.call('/api/memory/library?q=no-such-record')
        self.assertEqual((status, data['items'], data['filtered']), (200, [], 0))
        self.assertEqual(db.read_bytes(), before)
        with patch('veil.brain.brain_p4_api.library', side_effect=sqlite3.OperationalError):
            self.assertEqual(self.call('/api/memory/library'),
                             (503, {'error': 'Brain 数据库暂时无法读取，请稍后重试。'}))

    def test_memory_page_list_edit_and_delete_endpoints(self):
        calls = []

        class FixtureMemoryTools:
            def panel_edit(self, memory_id, changes, expected_sha256=''):
                calls.append(('edit', memory_id, changes))
                return True, 'saved'

            def panel_delete(self, memory_id):
                calls.append(('delete', memory_id))
                return False, 'not confirmed'

        self.hub.memory_tools = FixtureMemoryTools()
        self.assertEqual(self.call('/api/memory/edit', {'id': 'fixture-id', 'changes': {'title': 'New'}}, token='wrong')[0], 403)
        # Ticket 456 review: an edit without a concurrency token is refused, never written blindly.
        self.assertEqual(self.call('/api/memory/edit', {'id': 'fixture-id', 'changes': {'title': 'New'}})[0], 400)
        with patch('veil.brain.brain_p4_api.memory_sha256', return_value='a' * 64):
            self.assertEqual(self.call('/api/memory/edit', {'id': 'fixture-id', 'changes': {'title': 'New'},
                                                           'expected_sha256': 'a' * 64}),
                             (200, {'ok': True, 'message': 'saved'}))
        self.assertEqual(self.call('/api/memory/delete', {'id': 'fixture-id'})[0], 409)
        self.assertEqual(self.call('/api/memory/delete', {'nope': 1})[0], 400)
        self.assertEqual(calls, [('edit', 'fixture-id', {'title': 'New'}), ('delete', 'fixture-id')])

    def test_image_upload_is_token_bound_persisted_and_shown_as_one_chat_event(self):
        png = b'\x89PNG\r\n\x1a\nfictional'
        body = {'mime': 'image/png', 'name': 'fictional.png',
                'data': base64.b64encode(png).decode()}
        self.assertEqual(self.call('/api/media', body, token='wrong')[0], 403)

        def scenario(result):
            self.assertTrue(self.wait(lambda: self.hub.ready and not self.hub.busy))
            status, uploaded = self.call('/api/media', body)
            self.assertEqual(status, 201)
            media = uploaded['media']
            result['media'] = media
            self.assertTrue((self.store.root / 'test' / 'media' / '.uploads' /
                             media['filename']).exists())
            status, _ = self.call('/api/send', {'text': '[图片]', 'media': {'id': media['id']}})
            self.assertEqual(status, 200)
            self.assertTrue(self.wait(lambda: any(event['kind'] == 'assistant'
                                                 for event in self.hub.snapshot(0)['events'])))

        result = self.run_loop(scenario)
        media = result['media']
        self.assertEqual((self.store.root / 'test' / 'media' / media['filename']).read_bytes(), png)
        event = self.hub.snapshot(0)['events'][-1]
        events = self.hub.snapshot(0)['events']
        user_event = next(row for row in events if row['kind'] == 'user')
        self.assertLess(events.index(user_event), next(i for i, row in enumerate(events)
                                                      if row['kind'] == 'assistant'))
        self.assertEqual(user_event['media']['id'], media['id'])
        url = f'/media/{media["filename"]}?t={TOKEN}'
        for bad_url in (f'/media/{media["filename"]}', f'/media/{media["filename"]}?t=wrong'):
            with self.assertRaises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(f'http://127.0.0.1:{self.port}{bad_url}', timeout=5)
            self.assertEqual(denied.exception.code, 403)
        request = urllib.request.Request(f'http://127.0.0.1:{self.port}{url}')
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.read(), png)
        saved = next(row for row in reversed(self.store.read('test/chat.jsonl')) if row['role'] == 'user')
        self.assertEqual(saved['media']['id'], media['id'])
        self.assertEqual(saved['content'], '[图片]')
        self.assertNotIn('base64', json.dumps(saved))
        sent_user = next(item for item in self.model.call_args.args[0] if item['role'] == 'user')
        self.assertIsInstance(sent_user['content'], list)
        self.assertEqual(timeline_texts(sent_user['content'])[0], '[from desktop] What do you see in this photo?')
        self.assertEqual(sent_user['content'][-1], {
            'type': 'image_url', 'image_url': {
                'url': 'data:image/png;base64,' + base64.b64encode(png).decode()}})
        reopened_chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.assertEqual(next(row for row in reversed(reopened_chat.history_events)
                             if row['role'] == 'user')['media']['id'], media['id'])
        reopened_user = next(row for row in reversed(reopened_chat.history) if row['role'] == 'user')
        self.assertIsInstance(reopened_user['content'], list)
        self.assertEqual(reopened_user['content'][1], sent_user['content'][1])
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'other-state.json'),
                       media_root=self.store.root / 'test' / 'media')
        self.assertEqual(reopened.media.media_for_request('test-request-1')['id'], media['id'])
        self.assertEqual(reopened.submit('[图片]', 'test-request-1', media['id']), 'duplicate')

        # Losing an old photo must degrade that turn to a placeholder instead
        # of making the entire conversation impossible to reopen.
        (self.store.root / 'test' / 'media' / media['filename']).unlink()
        degraded = Chat(self.cfg, self.store, Budget(self.store), self.model)
        degraded_user = next(row for row in reversed(degraded.history) if row['role'] == 'user')
        self.assertEqual(without_time(degraded_user['content']), '[from desktop] [Lan sent a photo]')

    def test_expired_pending_upload_is_reclaimed_before_capacity_check(self):
        media_root = self.store.root / 'test' / 'expiring-media'
        hub = Hub('Test', ActivityState(self.store.root / 'test' / 'expiring-state.json'),
                  media_root=media_root)
        png = b'\x89PNG\r\n\x1a\nfictional'
        with patch('veil.chat.attachment_utils.MAX_PENDING_MEDIA', 1), patch('veil.server.web_agent.time.monotonic') as clock:
            clock.return_value = 10
            first = hub.media.save_media('image/png', png, 'first.png')
            self.assertIsNotNone(first)
            clock.return_value = 10 + 60 * 60 + 1
            second = hub.media.save_media('image/png', png, 'second.png')
        self.assertIsNotNone(second)
        self.assertIsNone(hub.media.pending_media_info(first['id']))
        self.assertFalse((media_root / '.uploads' / first['filename']).exists())

    def test_pending_upload_retry_reuses_slot_at_capacity(self):
        hub = Hub('Test', ActivityState(self.store.root / 'test' / 'retry-state.json'),
                  media_root=self.store.root / 'test' / 'retry-media')
        png = b'\x89PNG\r\n\x1a\nfictional'
        nonce = '1' * 32
        with patch('veil.chat.attachment_utils.MAX_PENDING_MEDIA', 1):
            first = hub.media.save_media('image/png', png, 'first.png', upload_id=nonce)
            self.assertIsNotNone(first)
            self.assertEqual(hub.media.save_media('image/png', png, 'first.png', upload_id=nonce), first)
            self.assertIsNone(hub.media.save_media('image/png', png + b'x', 'first.png', upload_id=nonce))
            self.assertIsNone(hub.media.save_media('image/png', png, 'other.png', upload_id=nonce))
            self.assertIsNone(hub.media.save_media('image/png', png, 'first.png', upload_id='2' * 32))
        self.assertEqual(list(hub.media.pending_media), [first['id']])

    def test_image_request_rejects_bad_metadata_and_commands(self):
        self.hub.busy = False
        png = base64.b64encode(b'\x89PNG\r\n\x1a\nfictional').decode()
        status, _ = self.call('/api/media', {'mime': 'image/png', 'name': 42, 'data': png})
        self.assertEqual(status, 400)
        status, _ = self.call('/api/send', {'text': 'hello', 'media': {'id': 'not-a-media-id'}})
        self.assertEqual(status, 400)
        self.assertFalse(self.hub.busy)
        status, _ = self.call('/api/send', {'text': 'hello', 'media': {'id': ''}})
        self.assertEqual(status, 400)
        self.assertFalse(self.hub.busy)
        status, _ = self.call('/api/send', {'text': 'hello', 'media': {}})
        self.assertEqual(status, 400)
        self.assertFalse(self.hub.busy)
        status, result = self.call('/api/media', {'mime': 'image/png', 'name': 'fictional.png', 'data': png})
        self.assertEqual(status, 201)
        self.hub.busy = False
        status, _ = self.call('/api/send', {'text': '/quit', 'media': {'id': result['media']['id']}})
        self.assertEqual(status, 400)
        self.assertFalse(self.hub.busy)

    def test_busy_send_commits_and_queues_a_pending_upload(self):
        png = base64.b64encode(b'\x89PNG\r\n\x1a\nfictional').decode()
        status, result = self.call('/api/media', {
            'mime': 'image/png', 'name': 'fictional.png', 'data': png})
        self.assertEqual(status, 201)
        media = result['media']
        self.hub.busy = True
        status, _ = self.call('/api/send', {'text': 'hello', 'media': {'id': media['id']}})
        self.assertEqual(status, 200)
        self.assertIsNotNone(self.hub.media.info(media['id']))
        self.assertIsNone(self.hub.media.pending_media_info(media['id']))

    def test_torn_final_media_index_row_keeps_completed_history(self):
        media_root = self.store.root / 'test' / 'torn-media'
        media_root.mkdir(parents=True)
        first = {'id': 'a' * 32, 'filename': ('a' * 32) + '.png', 'mime': 'image/png',
                 'name': 'first.png', 'request_id': 'first'}
        (media_root / 'index.jsonl').write_bytes(
            (json.dumps(first) + '\n' + '{"id":"torn').encode())
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'torn-state.json'),
                       media_root=media_root)
        self.assertEqual(reopened.media.info(first['id'])['request_id'], 'first')
        self.assertEqual((media_root / 'index.jsonl').read_text(), json.dumps(first) + '\n')

    def test_restart_removes_unindexed_final_media_from_interrupted_commit(self):
        media_root = self.store.root / 'test' / 'orphan-media'
        media_root.mkdir(parents=True)
        orphan = media_root / (('b' * 32) + '.jpg')
        orphan.write_bytes(b'orphan')
        Hub('Test', ActivityState(self.store.root / 'test' / 'orphan-state.json'),
            media_root=media_root)
        self.assertFalse(orphan.exists())

    def test_restart_recovers_unindexed_voice_recording_for_retry(self):
        media_root = self.store.root / 'test' / 'orphan-voice'
        media_root.mkdir(parents=True)
        media_id = 'c' * 32
        orphan = media_root / (media_id + '.webm')
        orphan.write_bytes(b'\x1a\x45\xdf\xa3fictional audio')
        (media_root / ('.' + media_id + '.voice-pending')).write_text(
            json.dumps({'id': media_id, 'mime': 'audio/webm', 'name': 'voice'}))
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'voice-recovery-state.json'),
                       media_root=media_root)
        recovered = reopened.media.info(media_id)
        self.assertEqual(recovered['request_id'], 'voice-' + media_id)
        self.assertIn('已恢复', recovered['transcription_error'])
        self.assertTrue((media_root / 'index.jsonl').exists())
        self.assertFalse((media_root / ('.' + media_id + '.voice-pending')).exists())

    def test_restart_does_not_adopt_unmarked_audio_in_character_media(self):
        media_root = self.store.root / 'test' / 'unmarked-voice'
        media_root.mkdir(parents=True)
        media_id = 'd' * 32
        audio = media_root / (media_id + '.webm')
        audio.write_bytes(b'\x1a\x45\xdf\xa3unrelated audio')
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'unmarked-state.json'),
                       media_root=media_root)
        self.assertIsNone(reopened.media.info(media_id))
        self.assertTrue(audio.exists())

    def test_voice_bytes_are_fsynced_before_index_commit(self):
        with patch('os.fsync') as sync, patch.object(
                self.hub.media, 'rewrite_index', side_effect=lambda index=None: self.assertTrue(sync.called)):
            media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional audio')
        self.assertIsNotNone(media)

    def test_committed_voice_stays_recoverable_until_chat_event_is_durable(self):
        media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional audio')
        request_id = 'request-voice-fixture'
        committed = self.hub.media.commit_media(media['id'], request_id, hashlib.sha256(b'hello').digest())
        self.assertTrue(committed['delivery_pending'])
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'voice-pending-state.json'),
                       media_root=self.store.root / 'test' / 'media')
        recovered = reopened.media.info(media['id'])
        self.assertTrue(recovered['delivery_pending'])
        reopened.finish_media_submission(True, 'hello', recovered, request_id)
        self.assertNotIn('delivery_pending', reopened.media.info(media['id']))

    def test_restart_does_not_replay_a_voice_send_outside_the_recent_history_window(self):
        media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional audio')
        media_id = media['id']
        self.hub.media.index[media_id]['request_id'] = 'voice-send-' + media_id
        self.hub.media.rewrite_index()
        voice_event_media = {key: media[key] for key in ('id', 'filename', 'mime', 'name', 'kind', 'transcript')}
        self.store.append('test/chat.jsonl', {
            'role': 'user', 'content': '[voice message] fictional transcript', 'time': '2026-10-23T10:00:00+08:00',
            'request_id': 'voice-send-' + media_id, 'media': voice_event_media})
        self.store.append('test/chat.jsonl', {
            'role': 'assistant', 'content': 'Fictional reply', 'time': '2026-10-23T10:00:02+08:00'})
        for index in range(25):
            stamp = f'2026-10-23T10:{index + 1:02d}:00+08:00'
            self.store.append('test/chat.jsonl', {'role': 'user', 'content': f'fictional turn {index}', 'time': stamp})
            self.store.append('test/chat.jsonl', {'role': 'assistant', 'content': f'fictional answer {index}', 'time': stamp})

        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.assertNotIn(media_id, {row.get('media', {}).get('id') for row in chat.history_events
                                    if isinstance(row.get('media'), dict)})
        with patch('veil.server.web_agent.run_chat', return_value=None):
            serve_chat(chat, self.hub)

        self.assertFalse(any(event.get('media', {}).get('id') == media_id for event in self.hub.events
                             if isinstance(event.get('media'), dict)))

    def test_restart_deletes_unsent_recordings_instead_of_replaying_them(self):
        silent = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional silence')
        failed = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional network failure')
        self.hub.media.record_voice_result(failed['id'], '', '语音识别服务返回 HTTP 500，请稍后重试。')
        sending = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional mid send')
        self.hub.media.index[sending['id']].update(request_id='voice-send-x', delivery_pending=True)
        self.hub.media.rewrite_index()
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'unsent-voice-state.json'),
                       media_root=self.store.root / 'test' / 'media')
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        with patch('veil.server.web_agent.run_chat', return_value=None):
            serve_chat(chat, reopened)
        pushed = {event['media']['id'] for event in reopened.events if isinstance(event.get('media'), dict)}
        for gone in (silent, failed):
            self.assertNotIn(gone['id'], pushed)
            self.assertNotIn(gone['id'], reopened.media.index)
            self.assertFalse((reopened.media.root / gone['filename']).exists())
        self.assertIn(sending['id'], reopened.media.index)

    def test_snapshot_exposes_the_same_capability_record_used_by_peter(self):
        record = 'CAPABILITY RECORD\n2026-10-22T00:00:00+00:00: Capability update: added fictional_tool.'
        self.hub.capability_record = lambda: record
        self.assertEqual(self.hub.snapshot(0)['capability_record'], record)

    def test_voice_media_is_served_and_page_has_audio_with_expandable_text(self):
        media_id = 'c' * 32
        media = {'id': media_id, 'filename': media_id + '.mp3',
                 'path': 'media/' + media_id + '.mp3', 'mime': 'audio/mpeg',
                 'name': 'voice message'}
        audio = b'ID3fictional'
        (self.store.root / 'test' / 'media' / media['filename']).write_bytes(audio)
        registered = self.hub.media.register_voice_media(media)
        self.assertEqual(registered['id'], media['id'])
        self.assertEqual(registered['request_id'], 'assistant-voice-' + media['id'])
        self.hub.media.rewrite_index()
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'resident-state.json'),
                       media_root=self.store.root / 'test' / 'media')
        self.assertEqual(reopened.media.info(media_id)['request_id'], registered['request_id'])
        request = urllib.request.Request(
            f'http://127.0.0.1:{self.port}/media/{media["filename"]}?t={TOKEN}')
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual((response.headers['Content-Type'], response.read()),
                             ('audio/mpeg', audio))


    def test_voice_is_sent_before_background_transcription_and_reaches_model_as_voice_text(self):
        raw = b'\x1a\x45\xdf\xa3fictional webm audio'
        started, release = threading.Event(), threading.Event()
        class Response:
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self): return b'{"text":"hello Peter"}'
        def transcribe(*_args, **_kwargs):
            started.set()
            if not release.wait(5):
                raise TimeoutError('fictional transcription gate timed out')
            return Response()

        def scenario(result):
            self.assertTrue(self.wait(lambda: self.hub.ready and not self.hub.busy))
            body = {'mime': 'audio/webm', 'name': 'voice.webm',
                    'data': base64.b64encode(raw).decode(), 'send_first': True}
            with patch('dotenv.dotenv_values', return_value={'EMBED_API_KEY': 'fictional'}), patch('veil.chat.voice_output.urlopen', side_effect=transcribe):
                status, uploaded = self.call('/api/voice', body)
                self.assertEqual(status, 202)
                self.assertEqual(uploaded['media']['transcript'], '')
                self.assertNotIn('transcript', uploaded)
                self.assertTrue(started.wait(2), 'background transcription did not start')
                status, _ = self.call('/api/send', {'text': '[voice message]',
                                                    'request_id': 'voice-send-' + uploaded['media']['id'],
                                                    'media': {'id': uploaded['media']['id']}})
                self.assertEqual(status, 200)
                self.assertTrue(self.wait(lambda: self.hub.snapshot(0)['transcribing_voice']))
                release.set()
                self.assertTrue(self.wait(lambda: any(event['kind'] == 'assistant'
                                                     for event in self.hub.snapshot(0)['events'])))
            media = uploaded['media']; result['media'] = media
            self.assertTrue(self.wait(lambda: not self.hub.busy))

        result = self.run_loop(scenario)
        media = result['media']
        self.assertEqual((self.store.root / 'test' / 'media' / media['filename']).read_bytes(), raw)
        saved = next(row for row in reversed(self.store.read('test/chat.jsonl')) if row['role'] == 'user')
        self.assertEqual(saved['content'], '[voice message] hello Peter')
        costs = self.store.read('costs.jsonl')
        self.assertEqual(sum(row['type'] == 'dispatch' for row in costs), 1)
        self.assertEqual(sum(row['type'] == 'settle' and float(row['amount']) > 0 for row in costs), 1)
        self.assertEqual(saved['media']['kind'], 'voice')
        sent = next(item for item in self.model.call_args.args[0] if item['role'] == 'user')
        self.assertEqual(without_time(sent['content']), '[from desktop] [voice message] hello Peter')

    def test_voice_upload_keeps_the_existing_synchronous_web_response_by_default(self):
        raw = b'\x1a\x45\xdf\xa3fictional webm audio'
        class Response:
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self): return b'{"text":"web transcript"}'
        with patch('dotenv.dotenv_values', return_value={'EMBED_API_KEY': 'fictional'}), patch(
                'veil.chat.voice_output.urlopen', return_value=Response()):
            status, result = self.call('/api/voice', {
                'mime': 'audio/webm', 'name': 'voice.webm',
                'data': base64.b64encode(raw).decode()})
        self.assertEqual(status, 200)
        self.assertEqual(result['transcript'], 'web transcript')
        self.assertEqual(result['media']['transcript'], 'web transcript')
        self.assertEqual(self.store.read('costs.jsonl'), [])

    def test_failed_voice_transcription_is_durable_and_retryable_without_sending(self):
        raw = b'\x1a\x45\xdf\xa3fictional webm audio'
        media = self.hub.media.save_voice('audio/webm', raw, 'voice.webm')
        with patch('dotenv.dotenv_values', return_value={'EMBED_API_KEY': 'fictional'}), patch(
                'veil.chat.voice_output.urlopen', side_effect=urllib.error.URLError(socket.gaierror(11001, 'getaddrinfo failed'))):
            transcript, error = self.hub.transcribe_voice(media['id'])
        self.assertIsNone(transcript)
        self.assertIn('DNS', error)
        self.assertIn('socket.gaierror', error)
        self.assertEqual(self.store.read('test/chat.jsonl'), [])
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'reopened-state.json'),
                       media_root=self.store.root / 'test' / 'media')
        retained = reopened.media.info(media['id'])
        self.assertEqual(retained['transcription_error'], error)
        self.assertEqual((reopened.media.root / retained['filename']).read_bytes(), raw)

        class Response:
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self): return b'{"text":"hello after retry"}'

        with patch('dotenv.dotenv_values', return_value={'EMBED_API_KEY': 'fictional'}), patch(
                'veil.chat.voice_output.urlopen', return_value=Response()):
            status, result = self.call('/api/voice/retry', {'media_id': media['id']})
        self.assertEqual(status, 200)
        self.assertEqual(result['transcript'], 'hello after retry')
        self.assertEqual(result['media']['transcript'], 'hello after retry')
        self.assertEqual(result['media']['transcription_error'], '')

    def test_voice_retry_reuses_an_active_background_transcription(self):
        media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional voice', 'voice.webm')
        started, release, retry_started = threading.Event(), threading.Event(), threading.Event()
        retry_result = []
        class Response:
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self): return b'{"text":"one transcription only"}'
        def transcribe(*_args, **_kwargs):
            started.set()
            if not release.wait(5):
                raise TimeoutError('fictional transcription gate timed out')
            return Response()
        with patch('dotenv.dotenv_values', return_value={'EMBED_API_KEY': 'fictional'}), patch(
                'veil.chat.voice_output.urlopen', side_effect=transcribe) as request:
            self.hub.start_voice_transcription(media['id'])
            self.assertTrue(started.wait(2), 'background transcription did not start')
            def retry():
                retry_started.set()
                retry_result.append(self.hub.retry_voice_transcription(media['id']))
            retry_thread = threading.Thread(target=retry)
            retry_thread.start()
            self.assertTrue(retry_started.wait(2))
            release.set()
            retry_thread.join(5)
            self.assertFalse(retry_thread.is_alive(), 'retry waited on a different transcription job')
            request.assert_called_once()
        self.assertEqual(retry_result, [('one transcription only', None)])

    def test_background_voice_transcription_has_a_bounded_worker_limit(self):
        medias = [self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional voice', f'voice-{i}.webm')
                  for i in range(5)]
        all_started, release = threading.Event(), threading.Event()
        started_count, started_lock = [0], threading.Lock()
        class Response:
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self): return b'{"text":"bounded worker result"}'
        def transcribe(*_args, **_kwargs):
            with started_lock:
                started_count[0] += 1
                if started_count[0] == 4:
                    all_started.set()
            if not release.wait(5):
                raise TimeoutError('fictional transcription gate timed out')
            return Response()
        with patch('dotenv.dotenv_values', return_value={'EMBED_API_KEY': 'fictional'}), patch(
                'veil.chat.voice_output.urlopen', side_effect=transcribe) as request:
            jobs = [self.hub.start_voice_transcription(media['id']) for media in medias[:4]]
            self.assertTrue(all_started.wait(5), 'four background workers did not start')
            rejected = self.hub.start_voice_transcription(medias[4]['id'])
            self.assertIsNone(rejected, 'excess work must be deferred for explicit retry')
            release.set()
            self.assertTrue(all(job.wait(5) for job in jobs), 'background worker did not finish')
            self.assertEqual(request.call_count, 4)
        self.assertIn('任务较多', self.hub.media.info(medias[4]['id'])['transcription_error'])

    def test_failed_chat_save_restores_voice_as_retryable_and_never_claims_delivery(self):
        raw = b'\x1a\x45\xdf\xa3fictional webm audio'
        media = self.hub.media.save_voice('audio/webm', raw, 'voice.webm')
        self.hub.media.record_voice_result(media['id'], 'hello Peter', '')
        digest = b'1' * 32
        committed = self.hub.media.commit_media(media['id'], 'fictional-request', digest)
        self.hub.finish_media_submission(False, '[voice message] hello Peter', committed,
                                         'fictional-request')
        retained = self.hub.media.info(media['id'])
        self.assertEqual(retained['request_id'], 'voice-' + media['id'])
        self.assertNotIn('submission_digest', retained)
        self.assertIn('没有交给 角色', retained['delivery_error'])
        self.assertFalse(any(event['kind'] == 'user' for event in self.hub.snapshot(0)['events']))

    def test_busy_voice_send_is_queued_with_same_idempotency_key(self):
        media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional audio', 'voice.webm')
        self.hub.media.record_voice_result(media['id'], 'hello Peter', '')
        self.hub.busy = True
        request_id = 'voice-send-' + media['id']
        status, _ = self.call('/api/send', {'text': '[voice message] hello Peter',
                                            'request_id': request_id, 'media': {'id': media['id']}})
        self.assertEqual(status, 200)
        retained = self.hub.media.info(media['id'])
        self.assertEqual(retained['transcript'], 'hello Peter')
        self.assertNotIn('delivery_error', retained)
        self.assertEqual(retained['request_id'], request_id)

        def scenario(_result):
            self.assertTrue(self.wait(lambda: self.hub.ready and not self.hub.busy))
            status, _ = self.call('/api/send', {'text': '[voice message] hello Peter',
                                                'request_id': request_id, 'media': {'id': media['id']}})
            self.assertEqual(status, 200)
            duplicate, _ = self.call('/api/send', {'text': '[voice message] hello Peter',
                                                   'request_id': request_id, 'media': {'id': media['id']}})
            self.assertEqual(duplicate, 200)
            self.assertTrue(self.wait(lambda: not self.hub.busy))

        self.run_loop(scenario)
        rows = [row for row in self.store.read('test/chat.jsonl') if row['role'] == 'user']
        self.assertEqual([row['content'] for row in rows].count('[voice message] hello Peter'), 1)
        self.assertNotIn('delivery_error', self.hub.media.info(media['id']))


    def test_photo_is_budgeted_as_vision_tokens(self):
        messages = [{'role': 'user', 'content': [
            {'type': 'text', 'text': 'fictional caption'},
            {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + 'A' * 5_000_000}},
        ]}]
        estimated = estimate_request_tokens(messages)
        self.assertGreaterEqual(estimated, 4096)
        self.assertLess(estimated, 5000)
        self.assertGreaterEqual(estimate_request_tokens(messages, calibration=0.24), 4096)

    def test_panel_shows_current_capabilities_without_adding_them_to_chat(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        def fake_loop(actual_chat, **_kwargs):
            actual_chat.send('fictional capability question')
        with patch('veil.server.web_agent.run_chat', side_effect=fake_loop):
            serve_chat(chat, self.hub)
        model_messages = self.model.call_args.args[0]
        self.assertFalse(any(item['content'].startswith('CURRENT CAPABILITIES') for item in model_messages))
        self.assertEqual(self.hub.snapshot(0)['current_capabilities'], chat.current_capability_snapshot())

    def test_chat_append_failure_releases_photo_output_buffer_and_stops_service(self):
        hub = self.hub
        hub.busy = False
        media = hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
        self.assertEqual(hub.submit('photo', 'failed-append', media['id']), 'accepted')
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        append = self.store.append
        def fail_chat_row(path, row):
            if path == chat.path:
                hub.output('buffered diagnostic')
                raise UserError('fictional disk failure')
            return append(path, row)
        with patch.object(self.store, 'append', side_effect=fail_chat_row):
            with self.assertRaises(UserError):
                serve_chat(chat, hub)
        self.assertTrue(hub.stopping)
        self.assertFalse(hub.defer_outputs)
        self.assertEqual(hub.deferred_outputs, [])
        self.assertFalse(any(e['kind'] == 'user' for e in hub.events))
        self.assertTrue(any(e['text'] == 'buffered diagnostic' for e in hub.events))
        self.model.assert_not_called()

    def test_slow_media_commit_does_not_block_events_or_other_handlers(self):
        hub = self.hub
        hub.busy = False
        media = hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
        entered, release = threading.Event(), threading.Event()
        commit = hub.media.commit_media
        results = []
        def slow_commit(*args):
            entered.set()
            if not release.wait(5):
                raise OSError('test timed out')
            return commit(*args)
        with patch.object(hub.media, 'commit_media', side_effect=slow_commit):
            worker = threading.Thread(target=lambda: results.append(
                hub.submit('photo', 'slow', media['id'])))
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(hub.cond.acquire(timeout=1), 'storage held the event lock')
                try:
                    hub.push('notice', 'responsive')
                    self.assertEqual(hub.submit('other', 'other'), 'busy')
                    self.assertEqual(hub.submit('photo', 'slow', media['id']), 'busy')
                    self.assertTrue(hub.inbox.empty())
                finally:
                    hub.cond.release()
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results, ['accepted'])
        self.assertFalse(hub.submission_pending)
        self.assertEqual(hub.submit('photo', 'slow', media['id']), 'duplicate')
        self.assertEqual(hub.inbox.qsize(), 1)

    def test_failed_media_commit_releases_admission_for_retry(self):
        hub = self.hub
        hub.busy = False
        media = hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
        with patch.object(hub.media, 'commit_media', side_effect=OSError('fictional')):
            self.assertEqual(hub.submit('photo', 'retry', media['id']), 'media_storage')
        self.assertFalse(hub.submission_pending)
        self.assertFalse(hub.busy)
        self.assertNotIn('retry', hub.submissions)
        self.assertEqual(hub.submit('photo', 'retry', media['id']), 'accepted')

    def test_submission_deduplication_window_is_bounded(self):
        hub = Hub('Test', ActivityState(self.store.root / 'test' / 'other-state.json'))
        with patch('veil.server.web_agent.MAX_SUBMISSIONS', 2):
            for text, request_id in (('one', 'one'), ('two', 'two')):
                hub.busy = False
                self.assertEqual(hub.submit(text, request_id), 'accepted')
            self.assertEqual(hub.submit('one', 'one'), 'duplicate')
            hub.busy = False
            self.assertEqual(hub.submit('three', 'three'), 'accepted')
            self.assertEqual(len(hub.submissions), 2)
            self.assertNotIn('one', hub.submissions)

    def test_failed_media_submission_allows_resubmission_with_same_request_id(self):
        hub = self.hub
        hub.busy = False
        media = hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
        self.assertEqual(hub.submit('look at this', 'retry-req-1', media_id=media['id']), 'accepted')
        self.assertIn('retry-req-1', hub.submissions)
        committed = hub.media.info(media['id'])
        hub.finish_media_submission(committed=False, text='look at this', media=committed, request_id='retry-req-1')
        self.assertNotIn('retry-req-1', hub.submissions)
        hub.busy = False
        self.assertEqual(hub.submit('look at this', 'retry-req-1', media_id=media['id']), 'accepted')

    def wait(self, predicate, seconds=5):
        end = threading.Event()
        for _ in range(int(seconds * 50)):
            if predicate():
                return True
            end.wait(0.02)
        return False

    def run_loop(self, scenario):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model,
                    approval=self.hub.approval, output=self.hub.output)
        result = {}

        def client():
            try:
                scenario(result)
            except BaseException as exc:  # reported in the main thread
                result['error'] = repr(exc)
            finally:
                self.hub.request_stop()

        thread = threading.Thread(target=client)
        thread.start()
        chat.life_records.set_auto_record_enabled(False)  # This fixture scripts only the conversation model.
        serve_chat(chat, self.hub)   # main thread: the chat loop uses signal handlers
        self.hub.stop()              # the loop and its chat writes have completed
        thread.join()
        self.assertNotIn('error', result, result.get('error'))
        return result

    def test_service_main_starts_isolated_chat_and_clears_endpoint_on_exit(self):
        from contextlib import nullcontext
        from veil.server import web_agent
        cfg_root = self.store.root.parent
        isolated_data = cfg_root / 'launcher-test-data'
        def connected(chat, hub, **options):
            endpoint = json.loads((isolated_data / 'web_service.json').read_text(encoding='utf-8'))
            request = urllib.request.Request(f"http://127.0.0.1:{endpoint['port']}/api/events",
                                             headers={'X-Token': endpoint['token']})
            with urllib.request.urlopen(request, timeout=4) as response:
                self.assertIsInstance(json.load(response)['events'], list)
            self.assertEqual(hub.media.root, isolated_data.resolve() / 'test' / 'media')
            self.assertTrue(options['acceptance'])
        with patch.object(web_agent, 'make_model', side_effect=lambda *_a, **_kw: (nullcontext(), self.model)), \
             patch.object(web_agent, 'serve_chat', side_effect=connected) as serving:
            self.assertEqual(web_agent.main(['--acceptance', '--character', 'test',
                                             '--config-root', str(cfg_root), '--data-dir', str(isolated_data)]), 0)
        serving.assert_called_once()
        self.assertFalse((isolated_data / 'web_service.json').exists())

    def test_rejects_wrong_token_host_and_origin(self):
        self.assertEqual(self.call('/api/events', token='wrong')[0], 403)
        self.assertEqual(self.call('/api/events', host='evil.example')[0], 403)
        self.assertEqual(self.call('/api/events', origin='http://evil.example')[0], 403)
        self.assertEqual(self.call('/api/send', {'text': 'x'}, token='wrong')[0], 403)
        self.assertEqual(self.call('/api/exit', {}, token='wrong')[0], 403)
        self.assertFalse(self.hub.stopping)
        self.assertEqual(self.call('/api/events')[0], 200)
        self.model.assert_not_called()

    def test_route_permission_matrix_keeps_token_and_game_origin_boundaries(self):
        from veil.server.http_routes import ApiRoutes

        get_paths = set(ApiRoutes._GET_ROUTES) | {
            '/api/health', '/api/config/overview', '/api/budget/summary',
            '/api/pending-approvals', '/api/peter-page/versions',
            '/api/memory/library', '/api/memory/read', '/api/memory/events',
            '/api/memory/event', '/api/attachment', '/api/attachment-text',
            '/api/brain/health', '/api/brain/health/export',
            '/api/diagnostics/memory-review', '/media/missing', '/sticker/missing',
        }
        post_paths = set(ApiRoutes._POST_ROUTES) | {
            '/api/brain/health/scan', '/api/brain/health/settings',
            '/api/memory/edit', '/api/life', '/api/media', '/api/voice',
            '/api/stickers/upload',
            '/api/diagnostics/handoff', '/api/diagnostics/verify-tool',
        }
        for path in sorted(get_paths):
            with self.subTest(method='GET', path=path):
                self.assertEqual(self.call(path, token='wrong')[0], 403)
        for path in sorted(post_paths):
            with self.subTest(method='POST', path=path):
                self.assertEqual(self.call(path, {}, token='wrong')[0], 403)
        self.assertEqual(self.call('/game/missing/file', token='wrong')[0], 404)
        self.assertEqual(self.call('/game/missing/score', {}, token='wrong')[0], 403)
        origin = f'http://127.0.0.1:{self.port}'
        self.assertEqual(self.call('/game/missing/score', {}, token='wrong', origin=origin)[0], 404)

    def test_retired_desktop_tidy_route_and_snapshot_field_are_absent(self):
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.assertNotIn('desktop_tidy_runs', self.call('/api/events')[1])
        status, _ = self.call('/api/desktop-tidy/revert', {'tidy_id': 'fixture-run'})
        self.assertEqual(status, 404)

    def test_ephemeral_port_uses_actual_port_for_host_validation(self):
        server = start_server(self.hub, TOKEN, 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        req = urllib.request.Request(f'http://127.0.0.1:{port}/api/events',
                                     headers={'X-Token': TOKEN})
        with urllib.request.urlopen(req, timeout=5) as response:
            self.assertEqual(response.status, 200)

    def test_activity_toggle_is_authorized_persistent_and_task_free(self):
        status, state = self.call('/api/events')
        self.assertEqual(status, 200)
        self.assertFalse(state['activity_enabled'])
        self.assertNotIn('token', state)
        self.assertEqual(self.call('/api/activity', {'enabled': True}, token='wrong')[0], 403)
        self.assertFalse(self.hub.activity.enabled())
        self.assertEqual(self.call('/api/activity', {'enabled': True})[0], 200)
        reopened = ActivityState(self.store.root / 'test' / 'resident-state.json')
        self.assertTrue(reopened.enabled())
        self.assertEqual(self.call('/api/activity', {'enabled': False})[0], 200)
        self.assertFalse(reopened.enabled())

    def test_activity_availability_transitions_are_dated_in_capability_history(self):
        from veil.tools.tools_agent import FilesystemTools
        manager = FilesystemTools.__new__(FilesystemTools)
        manager.cap_path = self.store.root / 'test' / 'capabilities.json'
        toolset = SimpleNamespace(tools=[], files=manager, description='Fictional tools.',
            capability_event=None, capability_event_model=None, capability_record=None)
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, tools=toolset)
        self.hub.activity_transition = lambda enabled: chat.set_activity_enabled(self.hub.activity, enabled)
        self.assertTrue(self.hub.set_activity(True))
        self.assertTrue(self.hub.set_activity(True))  # No event without a state transition.
        self.assertTrue(self.hub.set_activity(False))
        row = json.loads(manager.cap_path.read_text(encoding='utf-8'))
        updates = row['capability_updates']
        self.assertEqual(len(updates), 2)
        self.assertIn('was enabled', updates[0]['text'])
        self.assertIn('was paused', updates[1]['text'])
        self.assertTrue(all(datetime.fromisoformat(item['at']).utcoffset().total_seconds() == 0
                            for item in updates))

    def test_exit_saves_the_user_message_without_publishing_the_late_reply(self):
        gate = threading.Event()
        model_started = threading.Event()

        def slow_model(*_args, **_kwargs):
            model_started.set()
            gate.wait(5)
            return ('A fictional reply', 100, 20, 10)

        self.model.side_effect = slow_model
        result = {}

        def scenario(_):
            self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))
            self.assertEqual(self.call('/api/send', {'text': 'keep this message'})[0], 200)
            self.assertTrue(model_started.wait(5))

            result['first_exit'] = self.call('/api/exit', {})
            result['during'] = self.call('/api/events')[1]
            result['repeat_exit'] = self.call('/api/exit', {})
            result['send_while_stopping'] = self.call('/api/send', {'text': 'not sent'})
            result['activity_while_stopping'] = self.call('/api/activity', {'enabled': True})
            gate.set()
            self.assertTrue(self.wait(lambda: self.hub.stopped))

        self.run_loop(scenario)
        self.assertEqual((result['first_exit'][0], result['first_exit'][1]['state']),
                         (202, 'accepted'))
        self.assertTrue(result['during']['stopping'])
        self.assertFalse(result['during']['stopped'])
        self.assertEqual((result['repeat_exit'][0], result['repeat_exit'][1]['state']),
                         (202, 'stopping'))
        self.assertEqual(result['send_while_stopping'][0], 409)
        self.assertEqual(result['activity_while_stopping'][0], 409)
        self.assertFalse(self.hub.activity.enabled())
        self.assertTrue(self.hub.snapshot(0)['stopped'])
        self.assertEqual(self.call('/api/exit', {}), (200, {'ok': True, 'state': 'stopped'}))
        self.assertEqual([m['content'] for m in self.store.read('test/chat.jsonl')],
                         ['keep this message'])
        self.assertFalse(any(e['kind'] == 'assistant' for e in self.hub.events))

    def test_terminal_pause_commands_are_persisted_without_model_calls(self):
        results = {}

        def scenario(_):
            self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))
            self.assertEqual(self.call('/api/send', {'text': '/resume'})[0], 200)
            self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))
            self.assertTrue(self.hub.activity.enabled())
            self.assertEqual(self.call('/api/send', {'text': '/pause'})[0], 200)
            self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))
            results['paused'] = not self.hub.activity.enabled()
            self.call('/api/send', {'text': '/quit'})

        self.run_loop(scenario)
        self.assertTrue(results['paused'])
        self.model.assert_not_called()

    def test_message_round_trip_and_commands(self):
        def scenario(result):
            self.assertTrue(self.wait(lambda: self.call('/api/events')[1]['busy'] is False))
            self.assertEqual(self.call('/api/send', {'text': '你好 hello'})[0], 200)
            self.assertTrue(self.wait(lambda: any(e['kind'] == 'assistant'
                                                  for e in self.call('/api/events')[1]['events'])))
            self.assertTrue(self.wait(lambda: self.call('/api/events')[1]['busy'] is False))
            self.call('/api/send', {'text': '/cost'})
            self.assertTrue(self.wait(lambda: any('今天' in e['text'] for e in self.call('/api/events')[1]['events'])))
            self.assertEqual(self.call('/api/send', {'text': '/quit'})[0], 200)   # ends the loop normally

        self.run_loop(scenario)
        kinds = [(e['kind'], e['text']) for e in self.hub.events]
        self.assertIn(('user', '你好 hello'), kinds)
        self.assertIn(('assistant', 'A fictional reply'), kinds)
        self.assertTrue(any(k == 'notice' and '正在保存并退出' in t for k, t in kinds))
        self.assertEqual(self.model.call_count, 1)
        saved = self.store.read('test/chat.jsonl')
        self.assertEqual([m['content'] for m in saved], ['你好 hello', 'A fictional reply'])

    def test_second_message_while_busy_replaces_unsent_plain_draft(self):
        gate = threading.Event()
        def model(messages, **kwargs):
            if self.model.call_count == 1:
                gate.wait(5)
                return 'obsolete draft', 10, 5, 0
            return 'answer to both', 10, 5, 0

        self.model.side_effect = model

        def scenario(result):
            self.assertTrue(self.wait(lambda: self.call('/api/events')[1]['busy'] is False))
            result['first'] = self.call('/api/send', {'text': 'one', 'request_id': 'one'})[0]
            result['duplicate'] = self.call('/api/send', {'text': 'one', 'request_id': 'one'})[0]
            result['conflict'] = self.call('/api/send', {'text': 'different', 'request_id': 'one'})[0]
            # Ticket 150: Peter starts on "one" after the short typing grace; "two" then arrives mid-reply.
            self.assertTrue(self.wait(lambda: self.model.call_count == 1))
            result['second'] = self.call('/api/send', {'text': 'two', 'request_id': 'two'})[0]
            gate.set()
            self.assertTrue(self.wait(lambda: self.call('/api/events')[1]['busy'] is False))
            result['late_duplicate'] = self.call('/api/send', {'text': 'one', 'request_id': 'one'})[0]
            result['retry'] = self.call('/api/send', {'text': 'two', 'request_id': 'two'})[0]
            self.assertTrue(self.wait(lambda: any(e['text'] == 'answer to both'
                                                  for e in self.call('/api/events')[1]['events'])))

        result = self.run_loop(scenario)
        self.assertEqual((result['first'], result['duplicate'], result['conflict'], result['second'],
                          result['late_duplicate'], result['retry']), (200, 200, 409, 200, 200, 200))
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(timeline_texts(self.model.call_args.args[0][-1]['content']),
                         ['[from desktop] one', '[from desktop] two'])
        self.assertEqual([(m['role'], m['content']) for m in self.store.read('test/chat.jsonl')],
                         [('user', 'one'), ('user', 'two'), ('assistant', 'answer to both')])
        self.assertEqual([e['text'] for e in self.hub.events if e['kind'] == 'assistant'], ['answer to both'])

    def test_provider_failure_does_not_stop_web_chat_or_retry(self):
        self.model.side_effect = [RuntimeError('private provider detail'),
                                  ('A fictional reply', 100, 20, 10)]

        def scenario(result):
            self.assertTrue(self.wait(lambda: self.call('/api/events')[1]['busy'] is False))
            self.assertEqual(self.call('/api/send', {'text': 'first', 'request_id': 'first'})[0], 200)
            self.assertTrue(self.wait(lambda: any(e['kind'] == 'error'
                                                  for e in self.call('/api/events')[1]['events'])))
            self.assertTrue(self.wait(lambda: self.call('/api/events')[1]['busy'] is False))
            result['second'] = self.call('/api/send', {'text': 'second', 'request_id': 'second'})[0]
            self.assertTrue(self.wait(lambda: any(e['text'] == 'A fictional reply'
                                                  for e in self.call('/api/events')[1]['events'])))

        self.assertEqual(self.run_loop(scenario)['second'], 200)
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual([m['content'] for m in self.store.read('test/chat.jsonl')
                          if m['role'] == 'user'], ['first', 'second'])
        self.assertEqual(self.hub.chat.budget.totals()[2], 0)
        charges = [r for r in self.store.read('costs.jsonl') if r['type'] == 'settle' and float(r['amount']) > 0]
        self.assertEqual(len(charges), 2)
        self.assertEqual(charges[0]['amount'], charges[0]['reserved_amount'])

    def test_budget_blocked_photo_never_enters_chat_or_retries(self):
        from decimal import Decimal

        photo_id = 'photo-' + 'a' * 32 + '_' + 'b' * 32
        photo = self.hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
        self.model.return_value = ('Reply to the next text.', 100, 20, 0)

        def scenario(_result):
            self.assertTrue(self.wait(lambda: self.hub.ready and not self.hub.busy))
            budget = self.hub.chat.budget
            budget.bind_model_settings(None)
            budget.daily = Decimal('0.000001')
            self.assertEqual(self.call('/api/send', {
                'text': 'discard this photo and caption', 'request_id': photo_id, 'media': {'id': photo['id']},
            })[0], 200)
            self.assertTrue(self.wait(lambda: any(e['kind'] == 'error' and e.get('request_id') == photo_id
                                                  for e in self.hub.snapshot(0)['events'])))
            self.assertEqual(self.model.call_count, 0)
            incoming = self.store.read('test/incoming-submissions.jsonl')
            self.assertEqual([row['state'] for row in incoming if row.get('message_id') == photo_id][-1], 'failed')
            self.assertFalse(any(e.get('message_id') == photo_id and e['kind'] == 'user'
                                 for e in self.hub.snapshot(0)['events']))
            budget.daily = Decimal('10')
            self.assertEqual(self.call('/api/send', {'text': 'A new draft', 'request_id': 'new-text'})[0], 200)
            self.assertTrue(self.wait(lambda: any(e.get('text') == 'Reply to the next text.'
                                                  for e in self.hub.snapshot(0)['events'])))
            self.assertNotIn('discard this photo and caption', str(self.model.call_args))
            self.assertNotIn('image_url', str(self.model.call_args))

        self.run_loop(scenario)
        self.assertEqual(self.model.call_count, 1)
        self.assertEqual([r.get('message_id') for r in self.store.read('test/chat.jsonl') if r['role'] == 'user'],
                         ['new-text'])

    def test_request_reply_recovers_failure_without_resending_user_message(self):
        self.model.side_effect = [RuntimeError('private provider detail'),
                                  ('Recovered reply', 100, 20, 10)]

        def scenario(result):
            self.assertTrue(self.wait(lambda: self.call('/api/events')[1]['busy'] is False))
            self.call('/api/send', {'text': 'first', 'request_id': 'first'})
            self.assertTrue(self.wait(lambda: any(e['kind'] == 'error'
                                                  for e in self.call('/api/events')[1]['events'])))
            self.assertTrue(self.wait(lambda: self.call('/api/events')[1]['busy'] is False))
            from veil.chat.delivery import _record_reply_later_processing
            _record_reply_later_processing(self.hub.chat, {'id': 'unrelated'}, 'replied')
            result['retry'] = self.call('/api/request-reply', {})[0]
            self.assertTrue(self.wait(lambda: any(e['text'] == 'Recovered reply'
                                                  for e in self.call('/api/events')[1]['events'])))

        self.assertEqual(self.run_loop(scenario)['retry'], 202)
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual([m['content'] for m in self.store.read('test/chat.jsonl') if m['role'] == 'user'], ['first'])
        original = [row for row in self.store.read('test/message-processing.jsonl') if row['batch_id'] == 'first']
        self.assertEqual([row['state'] for row in original], ['pending', 'failed', 'replied'])

    def test_click_while_generating_does_not_retry_a_delivered_reply(self):
        self._press_request_reply_during_generation(fail=False)
        self.assertEqual(self.model.call_count, 1)

    def test_click_while_generating_can_recover_a_failed_reply(self):
        self._press_request_reply_during_generation(fail=True)
        self.assertEqual(self.model.call_count, 2)

    def _press_request_reply_during_generation(self, *, fail):
        started, release = threading.Event(), threading.Event()

        def generate(*args, **kwargs):
            if not started.is_set():
                started.set()
                self.assertTrue(release.wait(8))
                if fail:
                    raise RuntimeError('fictional provider outage')
            return 'One reply', 100, 20, 10

        self.model.side_effect = generate

        def scenario(result):
            self.assertTrue(self.wait(lambda: self.hub.ready and not self.hub.busy))
            self.assertEqual(self.call('/api/send', {'text': 'hello', 'request_id': 'original'})[0], 200)
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(self.call('/api/request-reply', {})[0], 202)
                self.assertEqual(self.call('/api/request-reply', {})[0], 202)
            finally:
                release.set()
            self.assertTrue(self.wait(lambda: any(e['text'] == 'One reply'
                                                  for e in self.call('/api/events')[1]['events'])))
            self.assertTrue(self.wait(lambda: not self.hub.busy and self.hub.inbox.empty()))

        self.run_loop(scenario)
        rows = self.store.read('test/chat.jsonl')
        self.assertEqual([r['content'] for r in rows if r['role'] == 'assistant'], ['One reply'])

    def test_empty_plain_reply_is_recoverable_after_restart(self):
        from veil.core.agent_types import EmptyReplyError

        initial = Chat(self.cfg, self.store, Budget(self.store), Mock(return_value=('', 10, 2, 0)))
        with self.assertRaises(EmptyReplyError):
            initial.send('first', message_id='first')
        failure = self.store.read('test/message-processing.jsonl')[-1]
        self.assertEqual(failure['state'], 'failed')
        self.assertEqual(failure['request_id'], initial.history_events[-1]['request_id'])

        def scenario(result):
            # run_loop opens a fresh Chat over the same durable store.
            self.assertTrue(self.wait(lambda: any(
                e['kind'] == 'error' and '接口没有返回文字回复' in e['text']
                for e in self.call('/api/events')[1]['events'])))
            result['retry'] = self.call('/api/request-reply', {})[0]
            self.assertTrue(self.wait(lambda: any(
                e['text'] == 'A fictional reply' for e in self.call('/api/events')[1]['events'])))

        self.assertEqual(self.run_loop(scenario)['retry'], 202)
        self.model.assert_called_once()
        self.assertEqual([(row['role'], row['content']) for row in self.store.read('test/chat.jsonl')],
                         [('user', 'first'), ('assistant', 'A fictional reply')])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'replied')

    def _restart_after_chat_change(self, action):
        from veil.server.chat_timeline import restore_chat_timeline
        self.model.side_effect = RuntimeError('fixture provider unavailable')

        def scenario(_result):
            self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))
            self.assertEqual(self.call('/api/send', {'text': 'fixture prior text', 'request_id': 'prior'})[0], 200)
            self.assertTrue(self.wait(lambda: any(e['kind'] == 'error'
                                                  for e in self.call('/api/events')[1]['events'])))
            self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))
            if action == 'recall':
                self.assertEqual(self.call('/api/message/action', {'action': 'recall', 'message_id': 'prior'})[0], 200)
            else:
                self.assertEqual(self.call('/api/send', {'text': '/new', 'request_id': 'next'})[0], 200)
                self.assertTrue(self.wait(lambda: any(e['kind'] == 'reset'
                                                      for e in self.call('/api/events')[1]['events'])))

        self.run_loop(scenario)
        reopened = Chat(self.cfg, self.store, Budget(self.store), self.model)
        fresh = Hub('Test', ActivityState(self.store.root / 'test/restart-state.json'),
                    media_root=self.hub.media.root)
        restore_chat_timeline(fresh, reopened)
        self.assertNotIn('fixture prior text', [event['text'] for event in fresh.events])
        self.assertFalse(any(event['kind'] == 'error' for event in fresh.events))

    def test_recall_removes_failed_receipt_on_restart(self):
        self._restart_after_chat_change('recall')

    def test_new_conversation_does_not_recover_previous_conversation_error(self):
        self._restart_after_chat_change('new')

    def test_bulk_expiry_stays_in_approval_history_not_connected_chat(self):
        from datetime import timedelta
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        pending = self.hub.chat.pending_approvals
        requests = [pending.add(f'fixture request {i}') for i in range(22)]
        future = datetime.now().astimezone() + timedelta(days=30)
        with patch('veil.tools.pending_approvals._now', return_value=future):
            for _ in range(2):
                status, items = self.call('/api/pending-approvals')
                self.assertEqual(status, 200)
                self.assertEqual(len(items['items']), 20)  # UI window stays unchanged.
                self.assertEqual(items['items'][0]['status'], 'expired')
                self.assertNotIn('expiry_receipts', items)
        self.assertEqual(len(requests), 22)
        self.assertEqual(pending.timeline(''), [])
        self.assertEqual(pending.context(), '')
        self.assertFalse(any('已过期' in row['text'] for row in self.hub.events))

    def test_due_calendar_read_error_surfaces_and_recovers_on_next_poll(self):
        from datetime import timedelta
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.hub.chat = chat
        current = datetime.now().astimezone()
        at = current - timedelta(minutes=10)
        with patch('veil.life.life_records.now', return_value=(current - timedelta(hours=2)).isoformat()):
            event = chat.life_records.write({'kind': 'event', 'title': 'fixture appointment', 'remind': True,
                                             'date': at.date().isoformat(), 'time': at.strftime('%H:%M')}, 'Lan')
        path = chat.life_records.path
        intact = path.read_bytes()
        path.write_text('{', encoding='utf-8')
        action = self.hub._input_fn()
        self.assertEqual(action.action, 'scheduled_notice')
        self.hub.output(action.payload)
        self.assertIn('日历提醒读取失败', self.hub.events[-1]['text'])
        path.write_bytes(intact)
        self.hub.next_calendar_poll = 0
        action = self.hub._input_fn()
        self.assertEqual(action.action, 'calendar_reminder_due')
        self.assertEqual(action.payload['id'], event['id'])

    def test_concurrent_distinct_sends_have_one_atomic_winner(self):
        gate = threading.Event()
        self.model.side_effect = lambda *a, **k: (gate.wait(5), ('slow', 10, 5, 0))[1]

        def scenario(result):
            self.assertTrue(self.wait(lambda: self.call('/api/events')[1]['busy'] is False))
            barrier = threading.Barrier(3)
            statuses = []
            # Hold the winner inside its admission write so the loser always meets the
            # reservation; otherwise a fast winner finishes first and both are accepted.
            release = threading.Event()
            persist = self.hub.chat.persist_incoming

            def held_persist(*args, **kwargs):
                release.wait(5)
                return persist(*args, **kwargs)

            self.hub.chat.persist_incoming = held_persist

            def send(text, request_id):
                barrier.wait()
                statuses.append(self.call('/api/send', {'text': text, 'request_id': request_id})[0])

            threads = [threading.Thread(target=send, args=('one', 'race-one')),
                       threading.Thread(target=send, args=('two', 'race-two'))]
            for thread in threads:
                thread.start()
            barrier.wait()
            self.assertTrue(self.wait(lambda: len(statuses) == 1))
            release.set()
            for thread in threads:
                thread.join(5)
            result['statuses'] = statuses
            gate.set()
            self.assertTrue(self.wait(lambda: any(e['kind'] == 'assistant'
                                                  for e in self.call('/api/events')[1]['events'])))

        result = self.run_loop(scenario)
        self.assertEqual(sorted(result['statuses']), [200, 409])
        self.assertEqual(self.model.call_count, 1)

    def test_approval_buttons_map_to_y_and_n(self):
        answers = {}

        def ask(name, prompt):
            answers[name] = self.hub.approval(prompt)

        for name, button in (('yes', 'y'), ('no', 'n')):
            thread = threading.Thread(target=ask, args=(name, f'Peter 想把内容写到 {name}.txt（新文件）。同意吗？y/N '))
            thread.start()
            self.assertTrue(self.wait(lambda: any(e['kind'] == 'approval' and name in e['text']
                                                  for e in self.hub.events)))
            pending = self.call('/api/events')[1]['pending']
            self.assertEqual(self.call('/api/approve', {'answer': button, 'id': pending})[0], 200)
            self.assertEqual(self.call('/api/approve', {'answer': 'y', 'id': pending})[0], 409)  # once only
            thread.join(5)
        self.assertEqual(answers, {'yes': 'y', 'no': 'n'})
        shown = [e['text'] for e in self.hub.events if e['kind'] == 'approval']
        self.assertEqual(shown[0], 'Peter 想把内容写到 yes.txt（新文件）。同意吗？y/N ')
        self.assertEqual(self.call('/api/approve', {'answer': 'maybe'})[0], 400)

    def test_stale_or_unasked_approval_answers_are_refused(self):
        # No approval pending: a stray click must not be remembered for the next one.
        self.assertEqual(self.call('/api/approve', {'answer': 'y', 'id': 1})[0], 409)
        self.assertEqual(self.call('/api/approve', {'answer': 'y'})[0], 409)
        result = {}
        thread = threading.Thread(target=lambda: result.update(a=self.hub.approval('Peter 想把内容写到 b.txt（新文件）。同意吗？y/N ')))
        thread.start()
        self.assertTrue(self.wait(lambda: self.hub.pending is not None))
        current = self.hub.pending
        self.assertEqual(self.call('/api/approve', {'answer': 'y', 'id': current + 1})[0], 409)  # wrong card
        self.assertEqual(self.call('/api/approve', {'answer': 'n', 'id': current})[0], 200)
        thread.join(5)
        self.assertEqual(result['a'], 'n')

    def test_stopping_a_turn_marks_an_open_approval_as_cancelled(self):
        result = {}
        self.hub.busy = True
        self.hub.chat = SimpleNamespace(user_stop=threading.Event())
        thread = threading.Thread(target=lambda: result.update(a=self.hub.approval('approve me')))
        thread.start()
        self.assertTrue(self.wait(lambda: self.hub.pending is not None))
        self.assertTrue(self.hub.stop_turn())
        thread.join(5)
        self.assertEqual(result['a'], 'cancel')

    def test_open_approval_times_out_with_a_distinct_result(self):
        with patch('veil.server.web_agent.APPROVAL_WAIT_SECONDS', 0):
            self.assertEqual(self.hub.approval('approve me'), 'timeout')
        self.assertIsNone(self.hub.pending)
        self.assertTrue(any(e['kind'] == 'notice' and '超时' in e['text'] for e in self.hub.events))

    def test_history_is_shown_on_open(self):
        self.store.append('test/chat.jsonl', {'role': 'user', 'content': 'earlier'})
        self.store.append('test/chat.jsonl', {'role': 'assistant', 'content': 'earlier reply'})

        def scenario(result):
            self.assertTrue(self.wait(lambda: self.call('/api/events')[1]['busy'] is False))
            result['events'] = self.call('/api/events')[1]['events']

        events = self.run_loop(scenario)['events']
        self.assertEqual([(e['kind'], e['text']) for e in events[:2]],
                         [('user', 'earlier'), ('assistant', 'earlier reply')])
        self.assertTrue(all(e['history'] and e['time'] for e in events[:2]))

    def test_multi_message_http_events_match_persisted_history(self):
        from tests.test_tools import ToolLoopTests
        fixture = ToolLoopTests()
        texts = ['Hello.', '你好。', 'See you，明天见。']
        calls = [fixture.tool_call('send_message', json.dumps({'text': text}), str(i))
                 for i, text in enumerate(texts)]
        self.cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 3})
        self.model.side_effect = [(fixture.message(calls), 100, 30, 0), (fixture.message(content=''), 120, 5, 0)]

        def scenario(result):
            self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))
            self.assertEqual(self.call('/api/send', {'text': 'hello'})[0], 200)
            self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))
            result['messages'] = [e['text'] for e in self.call('/api/events')[1]['events'] if e['kind'] == 'assistant']
            self.call('/api/send', {'text': '/cost'})
            self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))
            self.call('/api/send', {'text': '/quit'})

        self.assertEqual(self.run_loop(scenario)['messages'], texts)
        self.assertEqual([m['content'] for m in self.store.read('test/chat.jsonl')][1:], texts)
        self.assertEqual(self.model.call_count, 1)

    def test_dashboard_reads_recall_only_on_demand_and_only_when_the_source_changes(self):
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat.voice_style.path.write_text('Fixture voice style', encoding='utf-8')
        context_path = 'test/context-log.jsonl'
        recall_path = 'test/recall-diagnostics.jsonl'
        self.store.append(context_path, {'request_id': 'turn-a', 'kind': 'chat'})
        self.store.append(recall_path, {'request_id': 'turn-a', 'injected': ['old']})

        with patch.object(self.store, 'read_tail', wraps=self.store.read_tail) as tail:
            def recall_reads():
                return sum(call.args[0] == recall_path for call in tail.call_args_list)

            for _ in range(2):
                chat = self.call('/api/events?after=0&context=none')[1]
                self.assertNotIn('live_context', chat)
                self.assertNotIn('voice_style', chat)
                self.assertIn('pending', chat)
                self.assertIn('activity_enabled', chat)
                self.assertIn('active_background_jobs', chat)
                self.assertIn('tool_activity', chat)
                phone_settings = self.call('/api/events?after=0&context=voice')[1]
                self.assertEqual(phone_settings['voice_style']['text'], 'Fixture voice style')
                self.assertNotIn('live_context', phone_settings)
            self.assertEqual(recall_reads(), 0)
            for _ in range(2):
                full = self.call('/api/events?after=0')[1]
                self.assertEqual(full['live_context']['turns'][0]['recall']['injected'], ['old'])
            self.assertEqual(recall_reads(), 1)
            self.store.append(recall_path, {'request_id': 'turn-a', 'injected': ['changed']})
            full = self.call('/api/events?after=0')[1]
            self.assertEqual(full['live_context']['turns'][0]['recall']['injected'], ['changed'])
            self.assertEqual(recall_reads(), 2)

    def test_phone_push_suppresses_only_a_message_the_paired_foreground_chat_received(self):
        from tests.test_mobile_lan import KEY, MobileLanTest, serve
        from tests.test_phone_push import subscription
        from veil.autonomy import phone_push
        from veil.core.agent_types import ChatOutput
        from veil.server.local_http import save_endpoint
        from veil.server.mobile_gateway import create_server
        from http.client import HTTPConnection

        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        self.hub.ready = True
        save_endpoint(self.store.root / 'web_service.json', self.port, TOKEN,
                      self.server.RequestHandlerClass.gateway_token)
        gateway = create_server('127.0.0.1', 0, '127.0.0.0/24', self.store.root, KEY, self.cfg.id)
        gateway.scheme = 'https'

        def poll(port, after, view, binding, generation=None):
            started_at = self.hub.started_at if generation is None else generation
            receipt = f'{binding}:{view}' if generation is False else f'{binding}:{started_at}:{view}'
            connection = HTTPConnection('127.0.0.1', port, timeout=4)
            try:
                connection.request('GET', '/api/events?after=' + str(after),
                                   headers={'X-Token': KEY, 'X-Veil-Phone-View': receipt})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                return json.loads(response.read())
            finally:
                connection.close()

        completed = threading.Event()
        original = phone_push._deliver_web

        def deliver(*args):
            try:
                return original(*args)
            finally:
                completed.set()

        with serve(gateway) as port, patch.object(phone_push, '_deliver_web', side_effect=deliver), \
                patch.object(phone_push, '_send_web', return_value=201) as send:
            client = MobileLanTest()
            status, _, body = client.request(port, '/api/mobile/push', {'subscription': subscription()})
            self.assertEqual(status, 200)
            binding = json.loads(body)['binding']
            self.hub.output(ChatOutput('Test: foreground message', message_id='foreground'))
            self.assertFalse(completed.wait(0.2), 'give the opening app time to confirm delivery')
            messages = poll(port, 0, 'chat', binding)['events']
            current = next(row['id'] for row in messages if row.get('message_id') == 'foreground')
            poll(port, current, f'chat:{current}', binding)
            self.assertTrue(completed.wait(3))
            send.assert_not_called()

            with self.hub.cond:
                seen, visible, after, stamp = self.hub.phone_view
                self.hub.phone_view = seen, visible, after, stamp - 3
            completed.clear()
            self.hub.output(ChatOutput('Test: message as the app returns', message_id='returning'))
            self.assertFalse(completed.wait(0.2))
            messages = poll(port, current, 'chat', binding)['events']
            current = next(row['id'] for row in messages if row.get('message_id') == 'returning')
            poll(port, current, f'chat:{current}', binding)
            self.assertTrue(completed.wait(3))
            send.assert_not_called()

            completed.clear()
            self.hub.output(ChatOutput('Test: message as the app closes', message_id='closing'))
            self.assertTrue(completed.wait(3))
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[2], '给你发了一条新消息')

            for value, view in [(binding, 'other'), ('a' * 64, 'chat')]:
                completed.clear()
                poll(port, current, view, value)
                self.hub.output(ChatOutput('Test: still push', message_id=value + view))
                self.assertTrue(completed.wait(3))
            self.assertEqual(send.call_count, 3)

            from veil.server.settings_notices import publish_approval_request
            with patch('veil.windows.screen_pop.screen_state', return_value=(True, False, None)):
                for seen in (False, True):
                    completed.clear()
                    poll(port, current, 'chat', binding)
                    self.call('/api/screen-pop/next')
                    results = []
                    command = {'style': 'popup', 'text': 'fixture', 'count': 1}
                    worker = threading.Thread(target=lambda: results.append(self.hub.request_screen_pop(command)))
                    worker.start()
                    self.assertTrue(self.wait(lambda: self.call('/api/screen-pop/next')[1]['commands']))
                    pending = self.call('/api/screen-pop/next')[1]['commands'][0]
                    self.assertEqual(self.call('/api/screen-pop/claim', pending)[0], 200)
                    event = dict(pending, event='shown', total=1, style='popup')
                    self.assertEqual(self.call('/api/screen-pop/event', event)[0], 200)
                    worker.join(3)
                    self.assertEqual(results[0]['state'], 'shown')
                    current = self.hub.last_event_id
                    poll(port, current, f'chat:{current}' if seen else 'other', binding)
                    self.assertTrue(completed.wait(3))
                    self.assertEqual(send.call_count, 4)

            for seen in (True, False):
                completed.clear()
                publish_approval_request(self.hub, {'message_id': f'approval:{seen}:request',
                                                    'content': 'fixture', 'time': datetime.now().isoformat()})
                event = self.hub.last_event_id
                poll(port, event, f'chat:{event if seen else current}', binding)
                self.assertTrue(completed.wait(3))
                self.assertEqual(send.call_count, 4 if seen else 5)

            # Old DOM can carry a freshly reused numeric event id when a new Hub starts.
            completed.clear()
            self.hub.output(ChatOutput('Test: same id in another generation', message_id='restart'))
            current = self.hub.last_event_id
            poll(port, current, f'chat:{current}', binding, generation=self.hub.started_at - 1)
            self.assertTrue(completed.wait(3))
            self.assertEqual(send.call_count, 6, 'a receipt from before the restart must not suppress push')
            # A receipt from an older client without a generation is not proof either.
            completed.clear()
            self.hub.output(ChatOutput('Test: generation missing', message_id='legacy-phone'))
            current = self.hub.last_event_id
            poll(port, current, f'chat:{current}', binding, generation=False)
            self.assertTrue(completed.wait(3))
            self.assertEqual(send.call_count, 7)
            completed.clear()
            self.hub.output(ChatOutput('Test: rendered after restart', message_id='new-phone'))
            current = self.hub.last_event_id
            poll(port, current, f'chat:{current}', binding)
            self.assertTrue(completed.wait(3))
            self.assertEqual(send.call_count, 7)


    def test_screen_pop_keeps_probe_failure_distinct_from_locked(self):
        from veil.windows.screen_pop import screen_state
        from veil.windows.windows_observer import InputDesktopLocked, WindowsDesktopBackend

        for error, reason in [(RuntimeError('probe failed'), 'probe_failed'),
                              (InputDesktopLocked('secure desktop'), 'locked')]:
            with (patch('veil.windows.screen_pop.os.name', 'nt'),
                  patch.object(WindowsDesktopBackend, '_check_default_desktop', side_effect=error)):
                self.assertEqual(screen_state(), (False, False, reason))
                self.hub.screen_pop_requests = {'pending': {
                    'created': time.monotonic(), 'shown': False, 'cancelled': False, 'failure': None,
                }}
                self.assertEqual(self.hub.next_screen_pop(), [])
                self.assertEqual(self.hub.screen_pop_requests['pending']['failure'], reason)

    def test_locked_desktop_screen_pop_can_send_phone_without_claiming_windows_display(self):
        from tests.test_phone_push import subscription
        from veil.autonomy import phone_push

        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        files = FilesystemTools(self.store.root.parent, self.cfg, self.store)
        files.screen_pop_enabled = True
        phone_push.web_push_settings(self.store.root, self.cfg.id, {'subscription': subscription()})
        with patch('veil.tools.tools_agent.screen_state', return_value=(False, False, 'locked')), \
                patch.object(phone_push, '_send_web', return_value=201) as send:
            for style in ('popup', 'danmaku'):
                result, state, _ = files.invoke_screen_pop({'text': 'A private fixture', 'style': style},
                                                            handler=self.hub.request_screen_pop)
                self.assertEqual(state, '成功')
                self.assertIn('Nothing was displayed on Windows', result)
            self.assertEqual([c.args[1] for c in send.call_args_list], ['popup', 'danmaku'])
            self.assertFalse(self.hub.screen_pop_requests)
            self.assertEqual(len([e for e in self.hub.events if 'A private fixture' in e.get('text', '')]), 2)

    def test_first_chat_uses_live_tools_without_old_release_notes(self):
        from veil.autonomy.autonomy import AutonomyController
        cfg = replace(self.cfg, provider={**self.cfg.provider, 'max_input_tokens': 32000},
                      tools={'enabled': True, 'max_steps': 3},
                      autonomy={'interval_minutes': 90, 'daily_max_runs': 9,
                                'daily_budget_cny': 2, 'run_budget_cny': 1})
        self.model.return_value = (SimpleNamespace(content='A fictional reply', tool_calls=[]), 100, 20, 10)
        files = FilesystemTools(self.store.root.parent, cfg, self.store)
        chat = Chat(cfg, self.store, Budget(self.store), self.model, tools=files)
        self.hub.autonomy = AutonomyController(chat, self.hub)
        with patch('veil.server.web_agent.run_chat'):
            serve_chat(chat, self.hub)
        chat.send('hi')
        args, kwargs = self.model.call_args
        ordinary = str(args[0])
        for obsolete in ('fresh 10 messages', '20 tool steps', 'linked to Ombre',
                         'new messages may join your turn'):
            self.assertFalse(obsolete in ordinary, f'old announcement reached the model: {obsolete}')
        self.assertIn('stay_silent', str(kwargs.get('tools', [])))
        wake_hub = Hub('Test', self.hub.activity)
        wake_hub.activity.set(True)
        controller = AutonomyController(chat, wake_hub)
        controller.run()
        self.assertEqual(self.model.call_count, 2, controller.rows[-1]['result_reason'])
        wake = str(self.model.call_args.args[0])
        self.assertIn('0 of 9 used', wake)

    def test_startup_recovers_uncommitted_incoming_submissions(self):
        self.store.append('test/incoming-submissions.jsonl', {
            'role': 'user', 'content': 'saved before crash',
            'request_id': 'crash-id', 'message_id': 'crash-id',
            'state': 'received', 'time': '2026-10-28T12:00:00Z'
        })
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        hub = Hub('Test', ActivityState(self.store.root / 'test' / 'res-state.json'),
                  media_root=self.store.root / 'test' / 'media')
        hub.chat = chat

        # Simulate the startup recovery block
        from veil.server.web_agent import serve_chat
        with patch('veil.server.web_agent.run_chat'):
            serve_chat(chat, hub)

        self.assertFalse(hub.inbox.empty())
        item = hub.inbox.get_nowait()
        self.assertEqual(item[0], 'saved before crash')
        self.assertEqual(item[3], 'crash-id')
        self.assertIn('crash-id', hub.submissions)
        self.assertTrue(any(e.get('text') == 'saved before crash' for e in hub.events))


    def _phone_gateway(self, folder, token):
        from veil.server.local_http import save_endpoint
        from veil.server.mobile_gateway import create_server
        save_endpoint(Path(folder) / 'web_service.json', self.port, TOKEN,
                      self.server.RequestHandlerClass.gateway_token)
        server = create_server('127.0.0.1', 0, '127.0.0.0/24', folder, token, 'test')
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 5)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def _phone_send(self, port, token, text, request_id, *, device=None, media=None):
        from http.client import HTTPConnection
        headers = {'X-Token': token, 'Content-Type': 'application/json'}
        if device is not None:
            headers['X-Veil-Gateway'] = device
        connection = HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            body = {'text': text, 'request_id': request_id}
            if media:
                body['media'] = {'id': media['id']}
            connection.request('POST', '/api/send', json.dumps(body), headers)
            with connection.getresponse() as response:
                return response.status
        finally:
            connection.close()

    def test_phone_and_computer_sources_reach_the_model_and_the_next_wake(self):
        from veil.autonomy.autonomy import AutonomyController
        from veil.autonomy.wake_context import presence_text
        cfg = replace(self.cfg, autonomy={'interval_minutes': 1, 'daily_max_runs': 2,
                                          'daily_budget_cny': Decimal('2'), 'threads': False})
        chat = Chat(cfg, self.store, Budget(self.store), self.model)
        self.hub.chat = chat
        self.assertEqual(self.call('/api/send', {'text': 'from the computer',
                                                 'request_id': 'desktop-1'},
                                   origin=f'http://127.0.0.1:{self.port}')[0], 200)
        phone_token = 'phone-' * 5
        with tempfile.TemporaryDirectory() as folder:
            phone_port = self._phone_gateway(folder, phone_token)
            # The client header is ignored: only the gateway's own trusted entry marks the phone.
            self.assertEqual(self._phone_send(phone_port, phone_token, 'from the phone', 'phone-1',
                                              device='desktop'), 200)
        # Interleaved arrivals become one turn, and each message keeps its own entry.
        batch = self.hub._chat_batch(self.hub.inbox.get_nowait())
        self.assertEqual([(row['content'], row['source']) for row in batch.user_events],
                         [('from the computer', 'desktop'), ('from the phone', 'phone')])
        chat.send(str(batch), user_events=batch.user_events)
        messages = self.model.call_args.args[0]
        sent = next(str(message['content']) for message in messages if message['role'] == 'user')
        self.assertIn('[from desktop] from the computer', sent)
        self.assertIn('[from phone] from the phone', sent)
        rows = [row for row in self.store.read('test/chat.jsonl') if row.get('role') == 'user']
        # The marker is for the model only; the saved message keeps Lan's own words.
        self.assertEqual([(row['content'], row.get('source')) for row in rows],
                         [('from the computer', 'desktop'), ('from the phone', 'phone')])
        # A restart reads the same records back with their sources.
        reopened = Chat(cfg, self.store, Budget(self.store), self.model)
        self.assertEqual([(row['content'], row.get('source')) for row in reopened.history_events
                          if row.get('role') == 'user'],
                         [('from the computer', 'desktop'), ('from the phone', 'phone')])
        # The next autonomous wake reuses that same record plus the computer facts.
        clock = SimpleNamespace(observed_idle_seconds=lambda: 47 * 60.0)
        controller = AutonomyController(reopened, self.hub)
        controller.glance = SimpleNamespace(_input_clock=clock)
        controller._desktop_lock_probe = lambda: 'desktop unlocked'
        self.hub.activity.set(True)
        self.model.reset_mock()
        controller.run()
        self.assertTrue(self.model.called, controller.rows[-1]['result_reason'])
        wake_request = self.model.call_args.args[0]
        wake = str(wake_request)
        self.assertIn('[from desktop] from the computer', wake)
        self.assertIn('[from phone] from the phone', wake)
        self.assertIn('last chat message from phone', wake)
        self.assertIn('last computer keyboard/mouse input', wake)
        self.assertIn('desktop unlocked', wake)
        with tempfile.TemporaryDirectory() as folder:
            phone_port = self._phone_gateway(folder, phone_token)
            photo = self.hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
            self.hub.autonomy_busy = True
            self.assertEqual(self._phone_send(phone_port, phone_token, '[图片]', 'phone-steer',
                                              media=photo), 200)
        steer = self.hub.claim_steer(wait=False)
        self.assertIsNotNone(steer)
        self.hub.chat = reopened
        parts = reopened.accept_steer(steer, 'current-autonomy')['content']
        self.assertEqual([part['text'] for part in parts if part['type'] == 'text'],
                         ['[from phone] What do you see in this photo?'])
        last = self.store.read('test/chat.jsonl')[-1]
        self.assertEqual((last['request_id'], last['content'], last['source']),
                         ('current-autonomy', '[图片]', 'phone'))
        self.assertEqual(self._phone_send(self.port, TOKEN, 'unknown entrance', 'unknown-source'), 200)
        unknown = self.hub.inbox.get_nowait()
        self.assertIsNone(unknown[-1])
        index = next(i for i, row in enumerate(self.store.read('test/chat.jsonl'))
                     if row.get('message_id') == 'phone-steer')
        self.store.update_record('test/chat.jsonl', index, {'content': '[Message recalled]', 'recalled': True})
        # A recalled last message is not Lan's last message for the wake fact.
        index = next(i for i, row in enumerate(self.store.read('test/chat.jsonl'))
                     if row.get('message_id') == rows[-1]['message_id'])
        self.store.update_record('test/chat.jsonl', index,
                                 {'content': '[Message recalled]', 'recalled': True})
        presence = presence_text(controller, self.store.read('test/chat.jsonl'),
                                 datetime.now().astimezone())
        self.assertIn('last chat message from desktop', presence)

    def test_restart_keeps_the_source_of_a_phone_message_not_yet_processed(self):
        from veil.autonomy.wake_context import presence_text
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.hub.chat = chat
        phone_token = 'phone-' * 5
        voice = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional voice', duration=2)
        self.hub.media.record_voice_result(voice['id'], 'a voice message', None)
        with tempfile.TemporaryDirectory() as folder:
            phone_port = self._phone_gateway(folder, phone_token)
            self.assertEqual(self._phone_send(phone_port, phone_token, 'still queued',
                                              'phone-restart'), 200)
            self.assertEqual(self._phone_send(phone_port, phone_token, 'a voice message',
                                              'voice-restart', media=voice), 200)
        reopened = Chat(self.cfg, self.store, Budget(self.store), self.model)
        hub = Hub('Test', self.hub.activity, media_root=self.hub.media.root)
        with patch('veil.server.web_agent.run_chat'):
            serve_chat(reopened, hub, acceptance=True)
        batch = hub._chat_batch(hub.inbox.get_nowait())
        reopened.send(str(batch), user_events=batch.user_events)
        sent = str(self.model.call_args.args[0])
        self.assertIn('[from phone] still queued', sent)
        self.assertIn('[from phone] [voice message, 2s] a voice message', sent)
        rows = self.store.read('test/chat.jsonl')
        self.assertEqual([(row['message_id'], row['source']) for row in rows if row.get('role') == 'user'],
                         [('phone-restart', 'phone'), ('voice-restart', 'phone')])
        # An older record without a known entry must stay empty, not default to the computer.
        raw = {'role': 'user', 'content': 'an old message', 'time': datetime.now().astimezone().isoformat()}
        presence = presence_text(SimpleNamespace(glance=None, _desktop_lock_probe=lambda: ''),
                                 [raw], datetime.now().astimezone())
        self.assertNotIn('last chat message from', presence)

class StartupErrorTests(unittest.TestCase):
    def test_service_environment_refreshes_stale_windows_path(self):
        from veil.server import web_launcher

        class RegistryKey:
            def __init__(self, path):
                self.path = path

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        values = {
            ('machine', r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment'):
                r'C:\Windows\System32;E:\Program Files',
            ('user', r'Environment'): r'C:\Users\test\AppData\Roaming\npm',
        }
        registry = SimpleNamespace(
            HKEY_LOCAL_MACHINE='machine', HKEY_CURRENT_USER='user',
            OpenKey=lambda hive, subkey: RegistryKey(values[(hive, subkey)]),
            QueryValueEx=lambda key, name: (key.path, 1),
        )
        with patch.dict(sys.modules, {'winreg': registry}):
            result = web_launcher._service_environment(
                {'PATH': r'C:\stale;E:\Program Files'}, platform_name='nt')

        self.assertEqual(result['PATH'],
                         r'C:\Windows\System32;E:\Program Files;C:\Users\test\AppData\Roaming\npm;C:\stale')

    def test_launcher_waits_until_chat_loop_is_ready(self):
        from veil.server import web_launcher
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub('Test', ActivityState(Path(tmp) / 'state.json'))
            port = free_port()
            server = start_server(hub, TOKEN, port)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            endpoint = Path(tmp) / 'web_service.json'
            endpoint.write_text(json.dumps({'port': port, 'token': TOKEN}), encoding='utf-8')
            with patch.object(web_launcher, 'ENDPOINT', endpoint):
                self.assertIsNone(web_launcher.read_endpoint(require_ready=True))
                self.assertIsNotNone(web_launcher.read_endpoint())
                waiter = threading.Thread(target=lambda: self.assertRaises(EOFError, hub.input_fn))
                waiter.start()
                self.assertTrue(self.wait_for(lambda: hub.snapshot(0)['ready']))
                self.assertIsNotNone(web_launcher.read_endpoint(require_ready=True))
                hub.stop()
                waiter.join(5)

    def test_launcher_does_not_fall_back_when_health_endpoint_is_missing(self):
        from veil.server import web_launcher

        with tempfile.TemporaryDirectory() as tmp:
            endpoint = Path(tmp) / 'web_service.json'
            endpoint.write_text(json.dumps({'port': 12345, 'token': TOKEN}), encoding='utf-8')
            missing = urllib.error.HTTPError('http://127.0.0.1:12345/api/health', 404, 'not found', {}, None)
            with patch.object(web_launcher, 'ENDPOINT', endpoint), \
                 patch.object(web_launcher, 'urlopen', side_effect=missing) as request:
                self.assertIsNone(web_launcher.read_endpoint(require_ready=True))
                request.assert_called_once()
                self.assertTrue(request.call_args.args[0].full_url.endswith('/api/health'))

    def wait_for(self, condition):
        import time
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.05)
        return False

    def test_detached_service_leaves_startup_reason_for_launcher(self):
        from veil.server import web_agent
        from veil.server import web_launcher
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(web_agent, 'ROOT', root):
                self.assertEqual(web_agent.main(['--character', 'missing', '--no-browser']), 1)
            error = root / 'data' / 'web_service_error.txt'
            self.assertTrue(error.read_text(encoding='utf-8').strip())
            with patch.object(web_launcher, 'STARTUP_ERROR', error):
                message = web_launcher.startup_error()
            self.assertIn(error.read_text(encoding='utf-8').strip(), message)
            self.assertTrue(message.startswith(web_launcher.FAILED))
            with patch('veil.system.diagnostics.redact_text', side_effect=ValueError('private detail')), self.assertLogs(web_agent.logger) as warning:
                web_agent.save_crash_traceback(root / 'trace.txt', 'private detail')
            self.assertIn('ValueError', warning.output[0])
            self.assertNotIn('private detail', warning.output[0])
            self.assertFalse((root / 'trace.txt').exists())


if __name__ == '__main__':
    unittest.main()

