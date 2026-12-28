"""Experience extraction with a fake clock, synthetic chat, memory and model."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import Mock

import test_native_memory

from tests.timeline_support import without_time
from veil.brain.event_memory import EventMemory
from veil.brain.experience_batch import chat_source
from veil.brain.experience_memory import (
    COST_CATEGORY,
    ExperienceMemory,
    experience_cap,
    load_settings,
)
from veil.brain.memory_native import NativeMemoryTools
from veil.brain.storage.brain_authority import BrainAuthority, Sidecar, initialize
from veil.chat.chat_search import search_chat
from veil.core.agent_types import (
    QQ_CHANNEL_TAG,
    BudgetExceeded,
    UserError,
    message_id_for,
)
from veil.core.veil_agent import Budget, Character, Chat, Store

DAY1 = '2026-11-12'
PROVIDER = {'model': 'fake', 'max_input_tokens': 60000, 'input_cny_per_million': 2,
            'output_cny_per_million': 8, 'cached_input_cny_per_million': 1}


class FakeMemory:
    """The slice of memory_agent.Memory this feature uses."""

    def visible_records(self, ids, *, visibility_only=False):
        from veil.brain.storage.brain_read import BrainRead
        with BrainRead(self.db) as reader:
            return {k: {'body': self.content_for(k), 'title': self.items[k]['title'], 'locked': reader.state(k)['locked']}
                    for k in ids if self.refresh_visibility(k)}

    def revision_target(self, memory_id):
        return self.visible_records([memory_id]).get(memory_id)

    replacing_ids = frozenset()

    def experience_candidates(self, keys, *, events):
        from veil.brain.storage.brain_read import BrainRead
        with BrainRead(self.db) as reader:
            return {
                key: {'id': key, 'title': self.items[key]['title'], 'text': self.items[key]['content'],
                      'written': '', 'whole': True, 'rewritten_times': 0,
                      'full_chars': len(self.items[key]['content']), 'stages': []}
                for key in keys if self.refresh_visibility(key) and not reader.state(key)['locked']
            }

    def __init__(self):
        self.items, self.writes = {}, []
        self.searches, self.found = [], []

    def search(self, query, *, limit):
        self.searches.append(query)
        return [{'id': key} for key in self.found[:limit]]

    def call(self, name, args, *, via):
        assert name == 'trace_mem'
        self.writes.append(args['bucket_id'])
        self.items[args['bucket_id']]['content'] = args['content']
        return 'ok'

    def content_for(self, memory_id):
        item = self.items.get(memory_id)
        return None if item is None else item['content']

    def refresh_visibility(self, memory_id):
        return memory_id in self.items

    def context(self, *args, **kwargs):
        return []


def row(day, clock, role, content, number, **extra):
    return {'time': f'{day}T{clock}:00+08:00', 'role': role, 'content': content,
            'message_id': f'{day[-2:]}-{number}', **extra}


def long_talk(day, start_hour=10):
    """About 3,400 characters of fictional chat about changing the memory system."""
    rows = []
    for index in range(20):
        minute = f'{start_hour}:{index * 2:02d}'
        rows.append(row(day, minute, 'user', f'第{index}句：我想把你的记忆系统整个换掉，' + '说明' * 40, f'u{index}'))
        rows.append(row(day, minute, 'assistant', f'第{index}句：我不同意，这个想法有点怪。' + '理由' * 40, f'a{index}'))
    return rows


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')
        self.clock = [f'{DAY1}T09:00:00+08:00']
        self.budget = Budget(self.store, clock=lambda: self.clock[0])
        self.cfg = Character('fake', 'Peter', 'fictional persona', 20, 1024, dict(PROVIDER), 'fake', user_name='Lan')
        initialize(self.store.root / 'fake' / 'brain.db')
        self.memory = FakeMemory()
        self.memory.db = self.store.root / 'fake' / 'brain.db'
        self.stages, self.links = {}, []
        self.memory.event_memory = self._event_stub

        self.requests, self.replies, self.kwargs = [], [], []

        def model(messages, **kwargs):
            self.requests.append(messages)
            self.kwargs.append(kwargs)
            reply = self.replies.pop(0)
            if isinstance(reply, tuple):   # (text, finish_reason): a real call made with detail=True
                return reply[0], 2000, 3000, 0, reply[1]
            return reply, 2000, 200, 0
        self.model = model
        self.feature = self.make()

    def _event_stub(self, model):
        self.memory.store, self.memory.cfg = self.store, self.cfg
        self.memory.brain_authority = BrainAuthority(self.cfg, self.store)
        self.memory.sidecar = Sidecar(self.store, self.cfg.id)
        if not (self.cfg.memory or {}).get('events'):
            def record(text, title, *, source_key, related_memory_id=None, **_):
                if source_key and source_key in self.stages:
                    return {**self.stages[source_key], 'duplicate': True}
                mid = f'm{len(self.memory.items) + 1}'
                self.memory.writes.append(mid)
                self.memory.items[mid] = {'content': text, 'title': title}
                receipt = {'memory_id': mid, 'stage_id': 'stage-' + mid}
                if related_memory_id:
                    self.links.append((mid, related_memory_id))
                if source_key:
                    self.stages[source_key] = receipt
                return receipt

            return SimpleNamespace(record=record, event_for_memory=lambda _: None,
                                   event_row_for_memory=lambda _: None, revision_recorded=lambda _: False,
                                   dream_pass=lambda _: 0)
        return EventMemory(self.memory, model=model, budget=self.budget,
                           cost_category='experience_memory',
                           daily_cap=lambda: experience_cap(self.store, 'fake/experience-memory.json', None))

    def make(self, **overrides):
        # This Brain double skips Memory.__init__; run its legacy importer on simulated startup.
        from veil.brain.storage.brain_migrate import migrate_experience_reviews
        migrate_experience_reviews(self.store, self.cfg.id)
        return ExperienceMemory(self.cfg, self.store, self.budget, self.model, 'fake/chat.jsonl', self.memory,
                                load_settings({'enabled': True, **overrides}))

    def add(self, rows):
        for item in rows:
            self.store.append('fake/chat.jsonl', item)

    def due_conversation(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'

    def reply(self, entries=(), updates=()):
        self.replies.append(json.dumps({'entries': list(entries), 'updates': list(updates)}, ensure_ascii=False))

    def tidy(self, outcome, entries=(), updates=(), *, force=False):
        self.reply(entries, updates)
        self.assertEqual(self.feature.run_if_due(force=force), outcome)

    def sent(self, index=-1):
        return json.loads(self.requests[index][-1]['content'])


class TriggerTests(Fixture):
    def test_background_tick_records_failure_before_digest_without_sending(self):
        self.feature._recover_pending = Mock(side_effect=OSError('synthetic unreadable drafts'))
        self.feature.tick()
        last = self.feature.status()['last']
        self.assertEqual(last['kind'], 'error')
        self.assertIn('后台循环未完成', last['detail'])
        self.assertEqual(self.requests, [])

    def test_unwritable_failure_ledger_leaves_a_redacted_runtime_warning(self):
        self.due_conversation()
        self.feature.model = Mock(side_effect=OSError('private recovery detail'))
        log_path = self.store.root / self.feature.failures_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.mkdir()
        with self.assertLogs('veil.brain.experience_memory', level='WARNING') as captured:
            self.feature.tick()
        self.assertIn('Experience failure ledger could not be updated', '\n'.join(captured.output))
        self.assertNotIn('private recovery detail', '\n'.join(captured.output))
        self.assertEqual(self.requests, [])

    def test_deleting_digest_anchor_does_not_skip_the_next_user_message(self):
        for anchors in (None, ['12-old', '12-anchor']):
            with self.subTest(anchors=anchors):
                existing = self.store.read('fake/chat.jsonl')
                if existing:
                    self.store.remove_records('fake/chat.jsonl', list(range(len(existing))))
                self.add([
                    row(DAY1, '09:01', 'user', 'Reviewed', 'old'),
                    row(DAY1, '09:02', 'assistant', 'Last reviewed', 'anchor'),
                    row(DAY1, '09:03', 'user', 'New detail', 'new'),
                    row(DAY1, '09:04', 'assistant', 'New reply', 'answer'),
                ])
                checkpoint = {'kind': 'checkpoint', 'through_position': 2, 'through_message_id': '12-anchor'}
                if anchors is not None:
                    checkpoint['through_anchors'] = anchors
                self.store.append(self.feature.path, checkpoint)
                self.store.remove_records('fake/chat.jsonl', [1])
                pending = [item['id'] for item in self.make().pending()]
                self.assertEqual(pending[-2:], ['12-new', '12-answer'])
                if anchors is not None:
                    self.assertNotIn('12-old', pending)

class InputTests(Fixture):
    def test_experience_digest_never_exposes_sealed_whispers_from_either_speaker(self):
        self.add(long_talk(DAY1))
        incoming = {'time': f'{DAY1}T10:52:00+08:00', 'role': 'user',
                    'content': QQ_CHANNEL_TAG + '[悄悄话]' + json.dumps({'secret': 'inbound-secret', 'hint': 'paper'})}
        outgoing = row(DAY1, '10:51', 'assistant', '[悄悄话]' + json.dumps({'secret': 'outbound-secret', 'hint': 'ink'}), 'whisper')
        self.add([outgoing, incoming])
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply()
        self.feature.run_if_due()
        text = json.dumps(self.sent(), ensure_ascii=False)
        self.assertNotIn('inbound-secret', text)
        self.assertNotIn('outbound-secret', text)
        self.assertIn('chat:' + message_id_for(incoming), text)
        self.assertIn('chat:' + outgoing['message_id'], text)
        self.assertEqual(self.feature.pending(), [])
        self.assertEqual(self.make().pending(), [])

    def test_digest_waits_for_quiet_or_day_end_and_consumes_only_new_messages(self):
        day2 = '2026-11-13'
        self.add(long_talk('2026-11-01'))
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T10:45:00+08:00'  # last message was seven minutes ago
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertFalse(self.requests)
        self.clock[0] = f'{DAY1}T11:15:00+08:00'
        title = '她想换记忆系统'
        self.tidy('written', [{'title': title, 'text': '11月12日 Lan 想换掉我的记忆，我没同意。'}])
        self.assertEqual(self.memory.items['m1']['title'], title)
        self.assertTrue(all(m['time'].startswith(DAY1) for m in self.sent()['messages']))

        # A small mid-afternoon exchange waits until day end. A declined draft advances the cursor.
        self.add([row(DAY1, '15:00', 'user', '今天去看了牙医，' + '有点疼' * 40, 'dentist-u'),
                  row(DAY1, '15:01', 'assistant', '回来好好休息。' + '别吃硬的' * 30, 'dentist-a')])
        self.clock[0] = f'{DAY1}T20:00:00+08:00'
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.clock[0] = f'{DAY1}T23:40:00+08:00'
        self.tidy('skipped')
        self.assertEqual(len(self.memory.items), 1)
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual([m['time'][11:16] for m in self.sent()['messages']], ['15:00', '15:01'])

        # The late tail still gets considered next day and never replays the earlier batch.
        self.add([row(DAY1, '23:50', 'user', '睡前说一下，' + '明天要早起' * 30, 'late-u'),
                  row(DAY1, '23:58', 'assistant', '好，早点睡。' + '晚安' * 60, 'late-a')])
        self.clock[0] = f'{day2}T00:20:00+08:00'
        self.tidy('skipped')
        self.assertEqual([m['time'][11:16] for m in self.sent()['messages']], ['23:50', '23:58'])

        self.add(long_talk(day2, 14))
        self.clock[0] = f'{day2}T16:00:00+08:00'
        self.tidy('skipped')
        self.assertTrue(all(m['time'].startswith(day2) for m in self.sent()['messages']))
        self.assertEqual([e['id'] for e in self.sent()['earlier_entries']], ['m1'])

    def test_digest_does_not_dispatch_without_enough_conversation(self):
        self.clock[0] = f'{DAY1}T23:40:00+08:00'
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.add([row(DAY1, '23:40', 'user', '早', 'u'), row(DAY1, '23:41', 'assistant', '早呀', 'a')])
        self.clock[0] = f'{DAY1}T23:55:00+08:00'
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.requests, [])

    def test_only_what_they_said_out_loud_is_sent(self):
        self.add(long_talk(DAY1))
        self.add([row(DAY1, '10:50', 'assistant', '撤回的那句秘密话', 'gone', recalled=True),
                  row(DAY1, '10:51', 'assistant', '卡片', 'card', virtual_card={'kind': 'gift'}),
                  {'time': f'{DAY1}T10:52:00+08:00', 'role': 'tool', 'content': 'tool result text', 'message_id': 't'},
                  {'time': f'{DAY1}T10:53:00+08:00', 'role': 'assistant', 'content': None, 'message_id': 'n'}])
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply()
        self.feature.run_if_due()
        text = json.dumps(self.sent(), ensure_ascii=False)
        for hidden in ('撤回的那句秘密话', '卡片', 'tool result text'):
            self.assertNotIn(hidden, text)
        self.assertEqual({m['from'] for m in self.sent()['messages']}, {'Lan', 'Peter'})
        self.assertEqual(self.requests[0][0], {'role': 'system', 'content': 'fictional persona'})
        self.assertNotIn('message_id', text)

    def test_autonomous_messages_are_marked_as_sent_on_his_own(self):
        self.add(long_talk(DAY1))
        self.add([row(DAY1, '10:50', 'assistant', '我去岛上收了东西，给你留了言', 'own1',
                      autonomy_run_id='r1', autonomy_origin='the garden island game'),
                  row(DAY1, '10:51', 'assistant', '另一条', 'own2', autonomy_run_id='r2'),
                  row(DAY1, '10:52', 'assistant', '未送达的留言', 'rejected',
                      autonomy_run_id='r3', delivery_rejected='blocked')])
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply()
        self.feature.run_if_due()
        messages = self.sent()['messages']
        self.assertNotIn('未送达的留言', str(messages))
        marked = [m for m in messages if 'sent_on_your_own' in m]
        self.assertEqual([m['sent_on_your_own'] for m in marked],
                         ['after: the garden island game', 'during one of your autonomous wakes'])
        self.assertEqual(len(marked), 2)  # ordinary chat lines carry no mark
        self.assertIn('sent_on_your_own', self.requests[0][1]['content'])

    def test_a_single_long_message_is_split_and_not_marked_done_early(self):
        body = 'A fictional long message. ' + ('细节 ' * 6000) + 'TAIL-UNIQUE'
        self.add([row(DAY1, '10:00', 'user', body, 'u-long')])
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.tidy('skipped', force=True)
        rows = self.feature._events()
        partial = next(r for r in reversed(rows) if r['kind'] == 'checkpoint')['progress']
        self.assertGreater(partial['next_chunk'], 0)
        self.assertFalse(any(r['kind'] == 'chunk-progress' for r in rows))

        self.feature = self.make()
        resumed = self.feature.pending()
        self.assertEqual(resumed[0]['chunk'], partial['next_chunk'])
        self.assertTrue(resumed[-1]['text'].endswith('TAIL-UNIQUE'))
        for _ in range(7):
            if not self.feature.due():
                break
            self.tidy('skipped')
        self.assertLess(len(self.requests), 8)
        self.assertEqual(self.feature.pending(), [])
        sent_text = ''.join(message['text'] for request in self.requests
                            for message in json.loads(request[-1]['content'])['messages'])
        self.assertEqual(sent_text.count('细节'), 6000)
        self.assertIn('TAIL-UNIQUE', sent_text)
        final = next(r for r in reversed(self.feature._events()) if r['kind'] == 'checkpoint')
        self.assertEqual(final['through_message_id'], '12-u-long')

class WritingTests(Fixture):
    def first_entry(self):
        self.due_conversation()
        self.reply([{'title': '她想换记忆系统', 'text': '11月12日上午 Lan 想把我的记忆整个换掉，我没同意，觉得这想法有点怪。'}])
        self.feature.run_if_due()

    def test_changed_source_discards_the_old_digest_without_advancing(self):
        self.due_conversation()

        def edited(messages, **kwargs):
            self.store.update_record('fake/chat.jsonl', 0, {'content': 'Revised plan.'})
            return '{"entries":[{"title":"Trip","text":"Old plan."}]}', 1800, 120, 0

        self.feature.model = edited
        self.assertEqual(self.feature.run_if_due(), 'skipped')
        self.assertFalse(self.memory.items)
        self.feature = self.make()
        self.assertEqual(self.feature.pending()[0]['text'], 'Revised plan.')
        self.tidy('written', [{'title': 'Trip', 'text': 'Revised plan.'}])
        self.assertEqual(self.memory.items['m1']['content'], 'Revised plan.')

    def test_lans_edit_made_while_the_model_was_thinking_is_not_overwritten(self):
        self.first_entry()
        self.add(long_talk('2026-11-20', 14))
        self.clock[0] = '2026-11-20T16:00:00+08:00'
        self.reply(updates=[{'id': 'm1', 'text': '11月18日到20日，我对记忆系统改了主意。'}])
        memory, replies = self.memory, self.replies

        class EditFirst(list):
            def pop(self, index=-1):
                memory.items['m1']['content'] = 'Lan 改的：11月18日的事。'
                return replies.pop(index)
        self.replies = EditFirst()
        checkpoints_before = sum(row.get('kind') == 'checkpoint'
                                 for row in self.store.read('fake/experience-memory.jsonl'))
        with self.assertRaises(UserError):
            self.feature.run_if_due()
        self.assertEqual(self.memory.items['m1']['content'], 'Lan 改的：11月18日的事。')
        ledger = self.store.read('fake/experience-memory.jsonl')
        self.assertEqual(sum(row.get('kind') == 'checkpoint' for row in ledger), checkpoints_before)
        self.assertTrue(any(row.get('kind') == 'update-conflict' for row in ledger))
        self.assertTrue(self.feature.pending())

    def test_a_long_memory_peter_saved_is_found_read_whole_and_rewritten_in_place(self):
        # the tidy must not rewrite the whole memory from its first 1200 characters.
        body = '11月15日 ' + ('工具抽屉里的旧东西。' * 700) + '旧结尾事实。'
        self.assertGreater(len(body), 6000)
        self.memory.items['long'] = {'title': 'drawers', 'content': body}
        self.memory.found = ['long']
        self.due_conversation()
        updated = '11月15日 我把工具放进了新抽屉。' + ('后来每天都会拉开看一次。' * 120) + '新结尾事实。'
        self.tidy('written', updates=[{'id': 'long', 'text': updated}])
        self.assertTrue(self.memory.searches)
        shown, = self.sent()['earlier_entries']
        self.assertEqual(shown['id'], 'long')
        self.assertEqual(shown['text'], body)
        self.assertEqual(shown['full_chars'], len(body))
        self.assertNotIn('text_truncated', shown)
        self.assertEqual(self.memory.items['long']['content'], updated)
        self.assertEqual(len(self.memory.items), 1)

    def test_an_update_blocked_by_a_lock_is_applied_after_unlock(self):
        # Cubic review of 421: a draft kept because Lan locked the memory must not become unreachable.
        self.memory.items['m1'] = {'title': 'lamp', 'content': '11月12日的旧正文。'}
        self.memory.found = ['m1']
        self.due_conversation()

        def locking_model(messages, **kwargs):
            self.feature.sidecar.set_locked('m1', True)   # she locks it while the model is thinking
            return (json.dumps({'entries': [], 'updates': [{'id': 'm1', 'text': '11月12日的新正文，灯还在床边。'}]},
                               ensure_ascii=False), 1800, 150, 0)
        self.feature.model = locking_model
        self.assertIn(self.feature.run_if_due(), ('written', 'skipped'))
        self.assertEqual(self.memory.items['m1']['content'], '11月12日的旧正文。')
        deferred = [row for row in self.feature.recovery_items() if row.get('deferred')]
        self.assertEqual([(row['memory_id'], row['status']) for row in deferred], [('m1', 'pending')])
        self.assertEqual(self.feature._events()[-1]['deferred'], 1)
        self.assertEqual(self.feature.status()['last']['deferred'], 1)
        self.assertFalse(any(row.get('kind') == 'recovery-state' for row in self.feature._events()))
        self.feature.sidecar.set_locked('m1', False)
        model = Mock(side_effect=AssertionError('recovering a written draft must not call the model'))
        restart_store = Store(self.store.root)
        self.feature = ExperienceMemory(self.cfg, restart_store, self.feature.budget, model,
                                        self.feature.chat_path, self.memory, self.feature.settings)
        self.assertEqual(self.feature.run_if_due(), 'written')
        model.assert_not_called()
        self.assertEqual(self.memory.items['m1']['content'], '11月12日的新正文，灯还在床边。')
        self.assertEqual(self.feature.recovery_items()[0]['status'], 'recovered')
        writes = len(self.memory.writes)
        self.assertEqual(self.feature._recover_pending()['written'], 0)
        self.assertEqual(len(self.memory.writes), writes)

    def test_one_broken_deferred_update_does_not_block_the_next_one(self):
        self.memory.items.update({'m1': {'title': 'one', 'content': 'old one'},
                                 'm2': {'title': 'two', 'content': 'old two'}})
        self.add(long_talk(DAY1))
        for memory_id, old, new in (('m1', 'old one', 'new one'), ('m2', 'old two', 'new two')):
            self.store.append('fake/experience-memory.jsonl', {
                'kind': 'deferred-update', 'memory_id': memory_id, 'seen': old, 'text': new,
                'deferred_key': f'chat:batch:{memory_id}', 'message_ids': [long_talk(DAY1)[0]['message_id']], 'time': self.clock[0]})
        self.feature = self.make()  # restart after importing this historical ledger
        original = self.feature._save_update

        def fail_first(update, seen=None, source_key='', source=None, **kwargs):
            if update['id'] == 'm1':
                raise UserError('fictional failure')
            return original(update, seen, source_key, source, **kwargs)

        with mock.patch.object(self.feature, '_save_update', side_effect=fail_first):
            self.assertEqual(self.feature._recover_pending()['written'], 1)
        self.assertEqual(self.memory.items['m1']['content'], 'old one')
        self.assertEqual(self.memory.items['m2']['content'], 'new two')

    def test_a_legacy_deferred_draft_without_its_source_version_never_overwrites(self):
        self.memory.items['m1'] = {'title': 'lamp', 'content': 'Lan edited this'}
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'deferred-update', 'memory_id': 'm1', 'text': 'old automatic draft',
            'deferred_key': 'legacy:m1', 'time': self.clock[0]})
        self.feature = self.make()  # restart after importing this historical ledger
        self.assertEqual(self.feature._recover_pending()['written'], 0)
        self.assertEqual(self.memory.items['m1']['content'], 'Lan edited this')
        self.assertEqual(self.feature.recovery_items()[0]['status'], 'archived')

    def test_a_deferred_version_conflict_is_recorded_and_not_retried(self):
        self.add(long_talk(DAY1))
        lan_text = 'Lan edited this to say the automatic draft was wrong.'
        self.memory.items['m1'] = {'title': 'lamp', 'content': lan_text}
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'deferred-update', 'memory_id': 'm1', 'seen': 'old text', 'text': 'automatic draft',
            'deferred_key': 'chat:changed:m1', 'message_ids': [long_talk(DAY1)[0]['message_id']], 'time': self.clock[0]})
        self.feature = self.make()  # restart after importing this historical ledger
        self.assertEqual(self.feature._recover_pending()['written'], 0)
        self.assertEqual(self.feature._recover_pending()['written'], 0)
        self.assertEqual(self.memory.items['m1']['content'], lan_text)
        self.assertEqual(self.feature.recovery_items()[0]['last_error'], 'target changed since the draft')

    def test_library_fills_from_visible_hits_before_requesting_more_searches(self):
        self.memory.items = {str(i): {'title': str(i), 'content': 'Old note'} for i in range(8)}
        self.memory.replacing_ids = {'0'}
        self.feature.sidecar.set_locked('1', True)
        self.memory.found = list(self.memory.items)
        offers = self.feature._candidates([], [{'text': 'lamp ' * 900}])
        self.assertEqual({m['id'] for m in offers}, set('234567'))
        self.assertEqual(len(self.memory.searches), 2)

    def test_locked_memories_are_not_offered_and_overlong_ones_only_to_continue(self):
        # a memory too long to be read whole may be continued but never rewritten from a clipped view.
        self.memory.items['locked'] = {'title': 'a', 'content': '她改过并锁定的一条。'}
        self.memory.items['long'] = {'title': 'b', 'content': '账' * 70000 + '结尾'}
        self.memory.found = ['locked', 'long']
        self.feature.sidecar.set_locked('locked', True)
        self.due_conversation()
        self.reply([{'title': '后来', 'text': '11月13日又有了新的进展，我记着。', 'continues': 'long'}],
                   updates=[{'id': 'long', 'text': '想用一小段把两千字的旧账重写掉'}])
        self.feature.run_if_due()
        offered = self.sent()['earlier_entries']
        self.assertEqual([item['id'] for item in offered], ['long'])
        self.assertTrue(offered[0]['too_long_to_rewrite'])
        self.assertTrue(offered[0]['text'].endswith('结尾'))
        self.assertTrue(offered[0]['text_truncated'])
        self.assertEqual(self.memory.items['long']['content'], '账' * 70000 + '结尾')   # not rewritten
        new = self.memory.items['m3']                                         # the continuation was saved
        self.assertEqual(new['title'], '后来')
        self.assertEqual(self.links[-1], ('m3', 'long'))

    def test_a_long_later_stage_is_saved_whole_and_stays_linked(self):
        # no 600-character cap; a real development is kept whole, not cut into a fragment.
        self.memory.items['old'] = {'title': 'drawers', 'content': '11月15日我把工具放进了新抽屉。'}
        self.memory.found = ['old']
        self.due_conversation()
        long_text = '后来我被新抽屉绊了三次。' + '长' * 650
        self.tidy('written', [{'title': '被绊了', 'text': long_text, 'continues': 'old'}])
        self.assertEqual(len(self.requests), 1)                    # no shortening round at all
        self.assertEqual(self.memory.items['m2']['content'], long_text)
        self.assertEqual(self.links[-1], ('m2', 'old'))

    def test_a_memory_saved_before_the_sidecar_noted_saves_is_found_by_its_creation_time(self):
        self.memory.items['early'] = {'title': 'drawers', 'content': '11月15日上午我把工具放进了新抽屉。'}
        from contextlib import closing

        from test_brain_writer import seed_memory

        from veil.brain.storage.brain_writer import connect_write
        with closing(connect_write(self.memory.db)) as db:
            seed_memory(db, {'id': 'early', 'created': f'{DAY1}T09:00:00+08:00',
                               'body': self.memory.items['early']['content']})
        self.due_conversation()
        self.reply()
        self.feature.run_if_due()
        self.assertEqual([item['id'] for item in self.sent()['earlier_entries']], ['early'])

    def test_legitimate_quote_is_saved_while_secrets_and_unknown_targets_are_dropped(self):
        self.due_conversation()
        quoted = '11月12日她原话说：“我想把你的记忆系统整个换掉”，我记下了她当时的想法和我的判断。'
        self.tidy('written', [{'title': '原话与理解', 'text': quoted},
                    {'title': '密码', 'text': '她把 password: hunter2secret 告诉我了。'}],
                   updates=[{'id': 'not-mine', 'text': '改别人的记忆'}])
        self.assertEqual(len(self.memory.items), 1)
        self.assertEqual(self.memory.items['m1']['content'], quoted)
        self.assertEqual(self.store.read('fake/experience-memory.jsonl')[-1]['dropped'], 2)

    def failure_rows(self):
        return self.store.read('fake/experience-memory-failures.jsonl')

    def test_a_reply_cut_off_while_thinking_is_asked_again_without_thinking_and_saved(self):
        self.due_conversation()
        self.replies.append(('', 'length'))
        self.tidy('written', [{'title': '换记忆系统', 'text': '上午蓝想把我的记忆系统整个换掉，我没同意。'}])
        self.assertEqual(len(self.memory.items), 1)
        self.assertEqual(self.kwargs[0]['max_tokens'], 8000)
        self.assertNotIn('thinking', self.kwargs[0])           # the first try thinks as the model is set
        self.assertEqual(self.kwargs[1]['thinking'], 'prefer_disabled')
        self.assertTrue(self.kwargs[0]['detail'])
        last = self.store.read('fake/experience-memory.jsonl')[-1]
        self.assertEqual((last['kind'], last['retried_without_thinking']), ('checkpoint', 1))
        rows = self.failure_rows()
        self.assertEqual([(r['stage'], r['what'], r['finish_reason'], r['completion_tokens']) for r in rows],
                         [('first', 'cut_off', 'length', 3000)])
        self.assertEqual(self.feature.status()['last']['retried_without_thinking'], 1)

    def test_paid_malformed_reply_backs_off_when_repair_is_refused(self):
        self.due_conversation()
        request = Mock(side_effect=[('unusable', 'stop', 12), BudgetExceeded('no repair budget')])
        with mock.patch.object(self.feature, '_request', request):
            with self.assertRaises(UserError):
                self.feature.run_if_due()
        self.assertEqual(request.call_count, 2)
        self.assertEqual(self.feature.status()['last']['kind'], 'error')
        self.assertEqual(self.feature.retry_at().isoformat(), f'{DAY1}T12:30:00+08:00')
        self.assertEqual(self.memory.items, {})

    def test_input_window_drains_in_order_after_restart_and_never_reports_false_budget(self):
        self.cfg.provider['max_input_tokens'] = 16000
        talk = [row(DAY1, '10:00', 'user', str(i) + '虚构的画展' * 23, i) for i in range(100)]
        self.add(talk)
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        for _ in range(12):
            if not self.feature.pending():
                break
            self.tidy('skipped')
            self.feature = self.make()
        self.assertGreater(len(self.requests), 1)
        self.assertFalse(self.feature.pending())
        self.assertEqual([m['text'] for i in range(len(self.requests)) for m in self.sent(i)['messages']],
                         [r['content'] for r in talk])

    def test_invalid_decisions_preserve_input_and_an_explicit_skip_consumes_it(self):
        self.due_conversation()
        self.replies.extend(['{"entries":{}}', '{"updates":[{"id":"bad","content":"missing text"}]}'])
        with self.assertRaises(UserError):
            self.feature.run_if_due()
        self.feature = self.make()
        self.assertTrue(self.feature.pending())
        self.assertEqual(self.feature.status()['last']['kind'], 'error')
        self.tidy('skipped', force=True)
        self.assertFalse(self.feature.pending())

    def test_generic_context_leaves_output_room_for_experience_digest(self):
        self.cfg.provider['max_input_tokens'] = 32768
        self.memory.items['long'] = {'title': 'Earlier', 'content': 'a' * 100000}
        self.memory.found = ['long']
        self.due_conversation()
        self.tidy('skipped')
        self.assertFalse(self.sent()['earlier_entries'][0]['whole'])
        self.assertLessEqual(self.budget.input_tokens(self.feature._request_cfg(), self.requests[-1]), 24768)
        self.assertEqual(self.kwargs[-1]['max_tokens'], 8000)

    def test_format_repair_drops_the_invalid_reply_if_it_would_exceed_the_model_limit(self):
        from veil.core.facts import estimate_request_tokens

        messages = [{'role': 'user', 'content': '{"messages": []}'}]
        repair = self.feature._format_repair_messages(messages, '')
        limit = estimate_request_tokens(repair) + 32
        self.cfg.provider['max_input_tokens'] = limit
        self.replies.append('unusable draft. ' * 130)
        self.reply()
        self.assertEqual(self.feature._call_model(messages, {}, {}), {'entries': [], 'updates': []})
        self.assertEqual(self.requests, [messages, repair])
        self.assertLessEqual(estimate_request_tokens(self.requests[-1]), limit)

    def test_json_format_repair_does_not_resubmit_a_sensitive_invalid_reply(self):
        messages = [{'role': 'user', 'content': '{"messages": []}'}]
        bad_reply = 'unusable JSON containing password: fictional-secret-example'
        self.replies.append(bad_reply)
        self.reply()
        self.assertEqual(self.feature._call_model(messages, {}, {}), {'entries': [], 'updates': []})
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn(bad_reply, json.dumps(self.requests))
        self.assertEqual(self.failure_rows()[0]['output'], bad_reply)

    def test_a_reply_cut_off_twice_says_so_keeps_both_and_waits_longer_each_time(self):
        self.due_conversation()
        self.replies += [('{"entries":[{"title":"半', 'length'), ('', 'length')]
        with self.assertRaises(Exception):
            self.feature.run_if_due()
        self.assertEqual(self.memory.items, {})
        status = self.feature.status()
        self.assertIn('输出字数用完', status['last']['detail'])
        self.assertEqual(status['retry_at'], f'{DAY1}T12:30+08:00')
        rows = self.failure_rows()
        self.assertEqual([r.get('thinking') for r in rows], [None, 'prefer_disabled'])
        self.assertEqual(rows[0]['output'], '{"entries":[{"title":"半')
        # Not asked again every five minutes: 30 minutes, then 2 hours, then the next day. Never skipped.
        self.clock[0] = f'{DAY1}T12:20:00+08:00'
        self.assertEqual(self.feature.run_if_due(), 'waiting')
        self.assertEqual(len(self.requests), 2)
        self.clock[0] = f'{DAY1}T12:31:00+08:00'
        self.replies += ['no json here', 'still no json']
        with self.assertRaises(Exception):
            self.feature.run_if_due()
        self.assertEqual(self.feature.status()['retry_at'], f'{DAY1}T14:31+08:00')
        self.assertEqual(self.failure_rows()[-1]['what'], 'unreadable')
        self.assertEqual(self.failure_rows()[-1]['format_retried'], 1)
        self.assertEqual(len(self.requests), 4)   # first bad reply + one bounded format repair
        self.clock[0] = f'{DAY1}T14:32:00+08:00'
        self.replies += ['still nothing', 'still nothing']
        with self.assertRaises(Exception):
            self.feature.run_if_due()
        self.assertEqual(self.feature.status()['retry_at'], '2026-11-13T00:00+08:00')
        self.assertIn('格式仍不可用', self.feature.status()['last']['detail'])
        self.clock[0] = f'{DAY1}T23:59:00+08:00'
        self.assertEqual(self.feature.run_if_due(), 'waiting')
        self.clock[0] = '2026-11-13T00:01:00+08:00'
        self.tidy('skipped')
        self.assertIsNone(self.feature.status()['retry_at'])   # a finished run starts the count again

    def test_small_output_cap_shrinks_failed_batch_and_drains_tail_after_restart(self):
        self.cfg.provider['max_output_tokens'] = 1024
        messages = [row(DAY1, '10:00', 'user', f'fictional message {i:02d} ' + 'detail ' * 8, i)
                    for i in range(58)]
        self.add(messages)
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.replies += [('', 'length'), ('', 'length')]
        with self.assertRaises(UserError):
            self.feature.run_if_due()
        initial = len(self.sent(0)['messages'])
        self.assertLess(initial, 58)
        self.assertEqual(len(self.feature.pending()), 58)
        self.assertEqual(len(self.sent(1)['messages']), initial)
        self.assertEqual(self.feature._events()[-1]['next_batch_limit'], initial // 2)

        self.feature = self.make()
        self.clock[0] = f'{DAY1}T12:31:00+08:00'
        self.tidy('written', [{'title': 'A memory', 'text': 'I remembered our fictional conversation.'}])
        self.assertLessEqual(len(self.sent()['messages']), initial // 2)
        self.assertEqual(len(self.feature.pending()), 58 - len(self.sent()['messages']))
        self.feature = self.make()
        for _ in range(58):
            if not self.feature.pending():
                break
            self.tidy('skipped')
        self.assertEqual(self.feature.pending(), [])
        processed = [m['text'] for request in self.requests[2:]
                     for m in json.loads(request[-1]['content'])['messages']]
        self.assertEqual(processed, [m['content'].strip() for m in messages])
        self.assertNotIn('next_batch_limit', self.feature._events()[-1])

    def test_cutoff_survives_budget_blocked_retry(self):
        self.due_conversation()
        request = Mock(side_effect=[('', 'length', 1024), BudgetExceeded('repair budget used')])
        with mock.patch.object(self.feature, '_request', request), self.assertRaises(UserError):
            self.feature.run_if_due()
        count = len(self.feature.pending())
        self.assertEqual(count, 40)
        self.assertEqual(self.feature._events()[-1]['next_batch_limit'], count // 2)
        self.feature = self.make()
        self.clock[0] = f'{DAY1}T12:31:00+08:00'
        self.tidy('skipped')
        self.assertLess(len(self.sent()['messages']), count)
        self.assertTrue(self.feature.pending())

    def test_cutoff_limit_expires_before_new_chat(self):
        self.cfg.provider['max_output_tokens'] = 256
        self.add([row(DAY1, '10:00', 'user', 'a' * 200, 'short')])
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.replies += [('', 'length'), ('', 'length')]
        with self.assertRaises(UserError):
            self.feature.run_if_due(force=True)
        self.cfg.provider['max_output_tokens'] = 8000
        self.add([row(DAY1, '13:00', 'user', 'b' * 100, i) for i in range(30)])
        self.clock[0] = '2026-11-13T00:20:00+08:00'
        self.feature = self.make()
        for count in (1, 1, 30):
            self.tidy('skipped')
            self.assertEqual(len(self.sent()['messages']), count)
        self.assertFalse(self.feature.pending())

    def test_one_message_below_normal_chunk_size_can_shrink_and_resume_exactly(self):
        self.cfg.provider['max_output_tokens'] = 256
        body = '0123456789' * 119
        self.add([row(DAY1, '10:00', 'user', body, 'long')])
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.replies += [('', 'length'), ('', 'length')]
        with self.assertRaises(UserError):
            self.feature.run_if_due(force=True)
        original = len(self.sent(0)['messages'][0]['text'])
        self.assertLess(original, len(body))
        self.assertEqual(self.feature.pending()[0]['text'], body)
        self.assertEqual(self.feature._events()[-1]['next_batch_chars'], original // 2)
        self.feature = self.make()
        self.clock[0] = f'{DAY1}T12:31:00+08:00'
        self.tidy('written', [{'title': 'Part one', 'text': 'Fictional beginning.'}])
        progress = self.feature._events()[-1]['progress']
        self.assertEqual(progress['offset'], original // 2)
        self.feature = self.make()
        self.assertEqual(self.feature.pending()[0]['text'], body[progress['offset']:])
        for i in range(20):
            if not self.feature.pending():
                break
            self.tidy('written', [{'title': f'Part {i + 2}', 'text': f'Fictional part {i + 2}.'}])
        self.assertEqual(self.feature.pending(), [])
        covered = ''.join(m['text'] for req in self.requests[2:]
                          for m in json.loads(req[-1]['content'])['messages'])
        self.assertEqual(covered, body)
        self.assertEqual(len(self.stages), len(self.requests) - 2)
        self.assertNotIn('next_batch_chars', self.feature._events()[-1])

    def test_truncation_retries_once_then_keeps_sensitive_drafts_local(self):
        self.due_conversation()
        private = '她把 password: fictional-secret-example 告诉我了。'
        self.replies.append(('', 'length'))
        self.tidy('skipped', [{'title': '照抄', 'text': private}])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.kwargs[-1]['thinking'], 'prefer_disabled')
        self.assertEqual(self.feature.recovery_items()[0]['draft'], private)
        self.assertNotIn(private, json.dumps(self.requests, ensure_ascii=False))
        self.assertEqual(self.feature.status()['last']['unfixed'], 1)

    def test_only_the_newest_failures_are_kept(self):
        for number in range(25):
            self.feature._record_failure('first', 'unreadable', output=f'reply {number} ' + 'x' * 5000)
        rows = self.failure_rows()
        self.assertEqual(len(rows), 20)
        self.assertTrue(rows[0]['output'].startswith('reply 5 '))
        self.assertEqual(len(rows[-1]['output']), 4000)

    def test_daily_ceiling_stops_the_request(self):
        self.feature = self.make(daily_budget_cny='0.01')
        self.due_conversation()
        self.assertEqual(self.feature.run_if_due(), 'budget')
        self.assertEqual(self.requests, [])
        self.assertEqual(self.feature.due(), 'volume')   # the chat is still there for tomorrow

    def test_starting_one_role_cannot_settle_another_roles_live_reservation(self):
        own, _ = self.budget.reserve_amount('fake', 'fake', Decimal('0.01'), 'experience-memory')
        other, _ = self.budget.reserve_amount('other', 'fake', Decimal('0.01'), 'experience-memory')
        self.make()
        settled = {r['id'] for r in self.store.read('costs.jsonl') if r.get('type') == 'settle'}
        self.assertIn(own, settled)
        self.assertNotIn(other, settled)

    def test_protocol_retry_checks_its_own_cost_against_daily_ceiling(self):
        self.due_conversation()

        def first_reply(messages, **kwargs):
            self.requests.append(messages)
            self.feature.settings['daily_budget_cny'] = Decimal('0')
            return 'invalid', 2000, 200, 0

        self.feature.model = first_reply
        with self.assertRaises(UserError):
            self.feature.run_if_due()
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.feature.status()['last']['kind'], 'error')

    def test_cost_is_booked_under_its_own_category(self):
        self.first_entry()
        spent, _ = self.budget.category_totals('fake', None, COST_CATEGORY)
        self.assertGreater(spent, Decimal(0))
        self.assertIn('经历整理', self.budget.cost_lines()[0])


class ControlTests(Fixture):
    def test_unreadable_pending_work_is_not_reported_as_empty(self):
        with (mock.patch.object(ExperienceMemory, 'pending', side_effect=OSError('fixture private detail')),
              self.assertLogs('veil.brain.experience_memory', level='WARNING') as log):
            self.assertIsNone(self.feature.status()['pending_chars'])
        self.assertIn('OSError', log.output[0])
        self.assertNotIn('fixture private detail', log.output[0])

    def test_zero_cap_stays_closed_after_unreadable_state_and_toggle(self):
        self.feature.set_daily_budget(0)
        self.feature.set_enabled(False)
        self.assertEqual(self.feature._daily_cap(), 0)
        path = self.store.root / self.feature.switch_path
        path.write_text('{', encoding='utf-8')
        self.assertEqual(self.feature._daily_cap(), 0)
        self.feature.set_enabled(True)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['daily_budget_cny'], '0')

    def test_daily_budget_persists_across_switch_and_restart(self):
        self.assertEqual(self.feature.set_daily_budget('0.25'), Decimal('0.25'))
        self.feature.set_enabled(False)
        restarted = self.make()
        self.assertEqual(restarted._daily_cap(), Decimal('0.25'))
        self.feature.set_daily_budget('0.34')
        restarted.set_enabled(False)
        self.assertEqual(self.feature._daily_cap(), Decimal('0.34'))
        self.assertFalse(restarted.enabled())
        for amount in ('-1', 'NaN', 'too much'):
            with self.assertRaises(ValueError):
                restarted.set_daily_budget(amount)

    def test_running_event_tidy_reads_the_new_daily_limit_before_its_next_request(self):
        self.cfg.memory = {'events': {'enabled': True}}
        feature = self.make()
        requests = [{'role': 'user', 'content': 'Fictional story.'}]
        self.replies.append('First story.')

        def tidy(events, source):
            self.assertEqual(source, 'tidy')
            self.assertEqual(events.story._call_story_model(requests, 400)[0], 'First story.')
            feature.set_daily_budget(0)
            events.story._call_story_model(requests, 400)
            return 1

        with mock.patch.object(EventMemory, 'dream_pass', autospec=True, side_effect=tidy):
            self.assertEqual(feature._event_maintenance(), 1)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(sum(row.get('type') == 'reserve' for row in self.store.read('costs.jsonl')), 1)

    def write_one(self):
        self.due_conversation()
        self.reply([{'title': '她想换记忆系统', 'text': '11月12日 Lan 想换掉我的记忆，我没同意。'}])
        self.feature.run_if_due()

    def test_switch_off_stops_writing_and_injection(self):
        self.write_one()
        self.assertIn('我没同意', self.feature.context()['content'])
        self.feature.set_enabled(False)
        self.assertIsNone(self.feature.context())
        self.feature.set_enabled(True)
        self.memory.items['m1']['content'] = 'Later we agreed on a smaller change.'
        self.assertIn('Later we agreed on a smaller change.', self.feature.context()['content'])
        self.assertNotIn('我没同意', self.feature.context()['content'])
        self.clock[0] = '2026-11-16T12:00:00+08:00'
        self.assertIsNone(self.feature.context())
        self.assertIn('m1', self.memory.items)  # expiration of the recent block does not delete memory
        self.feature.set_enabled(False)
        self.assertIsNone(self.feature.context())
        self.add(long_talk('2026-11-16', 14))
        self.clock[0] = '2026-11-16T16:00:00+08:00'
        self.assertEqual(self.feature.run_if_due(), 'off')
        self.assertEqual(len(self.requests), 1)
        self.assertFalse(self.make().enabled())   # the switch survives a restart

    def test_default_is_off_without_the_setting(self):
        self.assertIsNone(Chat(self.cfg, self.store, self.budget, self.model, self.memory).experience)
        self.assertFalse(load_settings(None)['enabled'])
        with self.assertRaises(ValueError):
            load_settings({'enabld': True})

    def test_deleted_or_hidden_entry_leaves_the_context_and_cannot_be_updated(self):
        self.write_one()
        del self.memory.items['m1']   # what the memory page's delete does
        self.clock[0] = f'{DAY1}T12:01:00+08:00'
        self.assertIsNone(self.feature.context())
        self.add(long_talk('2026-11-13', 14))
        self.clock[0] = '2026-11-13T16:00:00+08:00'
        self.tidy('skipped', updates=[{'id': 'm1', 'text': '想把删掉的写回来。'}])
        self.assertEqual(self.sent()['earlier_entries'], [])
        self.assertEqual(self.memory.items, {})

class ChatPlacementTests(Fixture):
    def test_notes_follow_the_history_without_rewriting_its_prefix(self):
        self.cfg.memory = {'experience': {'enabled': True}}
        sent = []

        def chat_model(messages, **kwargs):
            sent.append([dict(m) for m in messages])
            return 'reply', 1000, 20, 800
        chat = Chat(self.cfg, self.store, self.budget, chat_model, self.memory)
        self.assertIsNotNone(chat.experience)
        chat.send('one')
        self.memory.items['m1'] = {'title': '她想换记忆系统', 'content': '11月12日 Lan 想换掉我的记忆，我没同意。'}
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'entry', 'memory_id': 'm1', 'title': '她想换记忆系统', 'time': self.clock[0]})
        self.clock[0] = f'{DAY1}T09:05:00+08:00'
        chat.send('two')
        chat.send('three')
        first, second, third = sent
        self.assertEqual(first[0]['content'], 'fictional persona')
        position = next(i for i, m in enumerate(second) if '[What you remember' in m['content'])
        self.assertIn('我没同意', second[position]['content'])
        history_at = next(i for i, row in enumerate(second)
                          if row['role'] == 'user' and without_time(row['content']) == 'one')
        self.assertLess(history_at, position)
        self.assertEqual(second[:history_at], first[:history_at])
        # The head before the conversation is stable; later history grows as the test sends more.
        head = next(i for i, row in enumerate(second) if row['role'] == 'user')
        head_third = next(i for i, row in enumerate(third) if row['role'] == 'user')
        self.assertEqual(third[:head_third], second[:head])
        self.assertIn(second[position], third)

class RealMemoryTests(test_native_memory.Fixture):
    """The update path against real memory_agent.Memory (BrainAuthority SQLite)."""
    setUp = test_native_memory.MemoryToolGuardTests.setUp

    def test_echoing_a_standalone_card_advances_the_batch_without_reporting_an_update(self):
        def echo(messages, **kwargs):
            card = json.loads(messages[-1]['content'])['earlier_entries'][0]
            return json.dumps({'entries': [], 'updates': [{'id': card['id'], 'text': card['text']}]}), 2000, 100, 0

        budget = Budget(self.store, clock=lambda: '2026-11-20T16:00:00+08:00')
        feature = ExperienceMemory(self.cfg, self.store, budget, echo, 'fake/chat.jsonl',
                                   self.memory, load_settings({'enabled': True}))
        self.store.append(feature.path, {'kind': 'entry', 'memory_id': 'mem001', 'time': budget.clock()})
        self.store.append(feature.path, {'kind': 'checkpoint', 'through_position': 0, 'through_message_id': None})
        for row in long_talk('2026-11-20', 14):
            self.store.append(feature.chat_path, row)
        self.assertEqual(feature.run_if_due(force=True), 'skipped')
        self.assertEqual(feature.status()['last']['updated'], 0)
        self.assertFalse(any(row.get('kind') == 'update' for row in feature._events()))
        self.assertFalse(feature.pending())

    def _deferred_update(self):
        feature = ExperienceMemory(self.cfg, self.store, Budget(self.store), Mock(),
                                   'fake/chat.jsonl', self.memory, load_settings({'enabled': True}))
        self.store.append(feature.path, {'kind': 'checkpoint', 'through_position': 0})
        self.store.append(feature.chat_path, long_talk(DAY1)[0])
        draft = {'ref': 'deferred', 'kind': 'update', 'id': 'mem001', 'draft': 'recovered body',
                 'seen': 'old memory body', 'deferred': True}
        feature._save_review('chat:batch:mem001', [draft], {}, chat_source(feature.pending()))
        return feature

    def test_pending_deletion_only_pauses_its_own_drafts(self):
        feature = self._deferred_update()
        tools = NativeMemoryTools(self.memory)
        mid = json.loads(tools.invoke('mem_shelf', {})[0])['items'][0]['memory_id']
        tools.invoke('hold', {'title': 'Lamp', 'content': 'Blue lamp.'})
        shelf = json.loads(tools.invoke('mem_shelf', {})[0])['items']
        other = next(row['memory_id'] for row in shelf if row['memory_id'] != mid)
        for i, target in enumerate((mid, mid, other)):
            draft = {'ref': 'deferred', 'kind': 'update', 'id': target, 'deferred': True,
                     'seen': self.memory.content_for(target), 'draft': 'New lamp.' if target == other else 'recovered body'}
            feature._save_review(f'batch-{i}', [draft], {}, chat_source(feature.pending()))
        tools.autonomy_mode = True
        result = tools.invoke('trace_mem', {'bucket_id': mid, 'delete': True, 'delete_reason': 'duplicate'})
        self.assertEqual(result[1], '成功', result)
        self.assertEqual(feature.run_if_due(), 'written')
        self.assertEqual(self.memory.content_for(other), 'New lamp.')
        self.assertEqual(feature.recovery_summary()['pending'], 3)
        tools.process_pending_deletions(lambda *_: 'n')
        self.assertEqual(feature._recover_pending()['written'], 1)
        self.assertEqual(self.memory.content_for(mid), 'recovered body')

    def test_unreadable_update_target_stays_pending_until_storage_recovers(self):
        from veil.brain.storage.brain_read import BrainRead
        feature = self._deferred_update()
        now = feature._now()
        feature.budget.clock = lambda: now.isoformat()
        with mock.patch.object(BrainRead, 'memories', side_effect=OSError('unavailable')):
            for _ in range(3):
                self.assertEqual(feature.run_if_due(), 'not_due')
                now += timedelta(hours=1)
        item = feature.recovery_items()[0]
        self.assertEqual((item['status'], item['attempts']), ('pending', 3))
        self.assertEqual(feature.run_if_due(), 'written')
        self.assertEqual(self.memory.content_for('mem001'), 'recovered body')

    def test_update_rewrites_through_trace_and_archives_the_old_version(self):
        clock = ['2026-11-20T16:00:00+08:00']
        budget = Budget(self.store, clock=lambda: clock[0])
        reply = json.dumps({'entries': [], 'updates': [{'id': 'mem001', 'messages': [2], 'text': '后来觉得还不错。'}]},
                           ensure_ascii=False)
        feature = ExperienceMemory(self.cfg, self.store, budget, lambda messages, **kw: (reply, 2000, 100, 0),
                                   'fake/chat.jsonl', self.memory, load_settings({'enabled': True}))
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'entry', 'memory_id': 'mem001', 'title': 'Old title', 'time': '2026-11-12T12:00:00+08:00'})
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'checkpoint', 'through_position': 0, 'through_message_id': None})
        for item in long_talk('2026-11-20', 14):
            self.store.append('fake/chat.jsonl', item)

        def edit_during_embedding(body):
            if body == '后来觉得还不错。':
                self.store.update_record(feature.chat_path, 1, {'content': 'Revised message.'})

        with mock.patch.object(self.memory, 'embedder', return_value=edit_during_embedding):
            with self.assertRaisesRegex(UserError, '没有推进游标'):
                feature.run_if_due()
        self.assertEqual(self.memory.content_for('mem001').strip(), 'old memory body')
        self.assertEqual(feature.pending()[1]['text'], 'Revised message.')
        self.assertEqual(feature.run_if_due(force=True), 'written')
        stored = self.memory.content_for('mem001')
        self.assertEqual('后来觉得还不错。', stored)
        self.assertIn('old memory body', self.memory._brain_read(lambda r: r.versions('mem001'))[0]['old_content'])
        receipt = next(r for r in feature._events() if r.get('kind') == 'update')
        self.assertEqual(receipt['source']['message_ids'], ['20-a0'])
        self.assertIn('后来觉得还不错', feature.context()['content'])


    def test_upgrade_keeps_a_committed_standalone_entry_and_reuses_the_event_stage_after_a_crash(self):
        self.cfg.memory['experience'] = {}
        feature = ExperienceMemory(self.cfg, self.store, Budget(self.store), Mock(),
                                   'fake/chat.jsonl', self.memory, load_settings({'enabled': True}))
        original = self.memory.content_for('mem001')
        old = 'chat:older-message'
        self.store.append(feature.path, {'kind': 'entry', 'source_key': old, 'entry_index': 0,
                                         'memory_id': 'mem001'})
        entry = {'title': 'Lamp', 'text': 'I left the lamp upstairs.', 'continues': 'mem001'}
        self.assertEqual(feature._save_entry(entry, None, old, 0), 'mem001')
        self.assertFalse(feature.events.stages())
        with mock.patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('interrupted')):
            with self.assertRaisesRegex(UserError, '还在等待恢复'):
                feature._save_entry(entry, None, 'chat:new-message', 0)
        self.assertEqual(feature.events.retry_pending(), 1)
        mid = feature._save_entry(entry, None, 'chat:new-message', 0)
        self.assertEqual(feature._save_entry({**entry, 'text': 'Another extraction phrasing.'}, None,
                                             'chat:new-message', 0), mid)
        self.assertNotEqual(mid, 'mem001')
        self.assertEqual(feature.sidecar.get(mid)['links'], ['mem001'])
        self.assertEqual(len(feature.events.stages()), 1)
        self.assertEqual(self.memory.content_for('mem001'), original)
        from veil.server.http_routes import ApiRoutes
        routes = ApiRoutes()
        routes.hub = SimpleNamespace(memory_tools=SimpleNamespace(events=feature.events, memory=self.memory))
        event_id = feature.events.event_for_memory(mid)
        for deleted in (False, True):
            if deleted:
                self.assertTrue(self.native.panel_delete('mem001')[0])
                self.assertEqual(feature.sidecar.get(mid)['links'], [])
            reply = routes._get_memory_event({'id': [event_id]})
            self.assertEqual(reply.status_code, 200)
            self.assertNotIn('related_memory_id', json.loads(reply.body)['stages'][0])

    def test_pending_event_is_retired_if_the_message_changed_before_recovery(self):
        self.check_pending_event_edit(legacy=False)

    def test_legacy_pending_event_uses_its_saved_time_before_embedding(self):
        self.check_pending_event_edit(legacy=True)

    def check_pending_event_edit(self, *, legacy):
        self.cfg.memory['experience'] = {}
        feature = ExperienceMemory(self.cfg, self.store, Budget(self.store), Mock(),
                                   'fake/chat.jsonl', self.memory, load_settings({'enabled': True}))
        self.store.append(feature.path, {'kind': 'checkpoint', 'through_position': 0})
        self.store.append(feature.chat_path, long_talk(DAY1)[0])
        source = chat_source(feature.pending())
        if legacy:
            source.pop('versions')
            source.pop('version')
        with mock.patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError):
            with self.assertRaises(UserError):
                feature._save_entry({'title': 'Trip', 'text': 'Old plan.'}, source, 'chat:trip', 0)
        changes = {'content': 'Revised plan.'}
        if legacy:
            saved = datetime.fromisoformat(feature.events.pending_stages()[0]['saved_at'])
            changes['edited_at'] = (saved + timedelta(seconds=1)).isoformat()
        self.store.update_record(feature.chat_path, 0, changes)
        embed = Mock()
        with mock.patch.object(self.memory, 'embedder', return_value=embed):
            self.assertEqual(feature.events.retry_pending(), 0)
        embed.embed.assert_not_called()
        self.assertFalse(feature.events.story.read_events('event-stages', stage_scope='runnable'))
        self.assertFalse(feature.events.stages())

    def test_replay_with_edited_input_replaces_one_stage_even_if_its_receipt_was_lost(self):
        self.cfg.memory['experience'] = {}
        feature = ExperienceMemory(self.cfg, self.store, Budget(self.store), None,
                                   'fake/chat.jsonl', self.memory, load_settings({'enabled': True}))
        self.store.append(feature.path, {'kind': 'checkpoint', 'through_position': 0})
        self.store.append(feature.chat_path, long_talk(DAY1)[0])

        def save(text):
            return feature._save_entry({'title': 'Trip', 'text': text}, chat_source(feature.pending()), 'chat:trip#0', 0)

        with mock.patch.object(self.store, 'append', side_effect=OSError('receipt lost')):
            with self.assertRaises(OSError):
                save('Old port.')
        self.store.update_record(feature.chat_path, 0, {'content': 'New port.'})
        mid = save('New port.')
        self.assertIsNone(save('Another phrasing.'))
        self.assertEqual(self.memory.content_for(mid), 'New port.')
        self.assertEqual([s['text'] for s in feature.events.stages()], ['New port.'])
        self.assertEqual(len([row for row in feature._events() if row['kind'] == 'entry']), 1)

    def test_pending_event_survives_hard_deletion_of_its_related_note_without_a_dangling_link(self):
        self.cfg.memory['experience'] = {}
        feature = ExperienceMemory(self.cfg, self.store, Budget(self.store), Mock(),
                                   'fake/chat.jsonl', self.memory, load_settings({'enabled': True}))
        entry = {'title': 'Lamp', 'text': 'I took the lamp upstairs.', 'continues': 'mem001'}
        with mock.patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('interrupted')):
            with self.assertRaisesRegex(UserError, '还在等待恢复'):
                feature._save_entry(entry, None, 'chat:first', 0)
        pending = feature.events.story.read_events('event-stages', stage_scope='runnable')
        self.assertTrue(pending)
        self.assertEqual(pending[0]['related_memory_id'], 'mem001')
        self.assertTrue(self.native.panel_delete('mem001')[0])
        self.assertNotIn('related_memory_id', feature.events.story.read_events('event-stages', stage_scope='runnable')[0])
        with mock.patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('interrupted')):
            with self.assertRaises(UserError):
                feature._save_entry({**entry, 'text': 'A different lamp.'}, None, 'chat:late', 0)
        pending = feature.events.story.read_events('event-stages', stage_scope='runnable')
        self.assertEqual(len(pending), 2)
        self.assertTrue(all('related_memory_id' not in row for row in pending))
        self.assertEqual(feature.events.retry_pending(), 2)
        mid = feature._save_entry(entry, None, 'chat:first', 0)
        self.assertEqual(self.memory.content_for(mid), entry['text'])
        self.assertTrue(self.memory.deleted_for('mem001'))
        self.assertNotIn('mem001', feature.sidecar.get(mid).get('links', ()))

    def test_experience_only_startup_recovers_stages_without_routing_plain_holds_to_events(self):
        self.cfg.memory['experience'] = {'enabled': False}
        events = self.memory.event_memory()
        with mock.patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('interrupted')):
            self.assertTrue(events.record('I walked home in the rain.', 'Walk')['pending'])
        model = Mock(side_effect=AssertionError('no model configured'))
        tools = NativeMemoryTools(self.memory, model=model)
        model.assert_not_called()
        reply, status, _ = tools.invoke('hold', {'title': 'Lamp', 'content': 'I bought a reading lamp.'})
        self.assertEqual(status, '成功', reply)
        self.assertIn('memory_id: ', reply)
        self.assertFalse(events.event_for_memory(reply.split('memory_id: ')[1].split()[0]))
        self.assertEqual(events.retry_pending(), 0)
        event_id = next(iter(events.events()))
        projection = events.detail(event_id)['memory_id']
        self.assertIn('I walked home in the rain.', self.memory.content_for(projection))
        self.assertEqual(tools.invoke('read_memory', {'memory_id': projection})[1], '成功')
        for settings in (None, {'enabled': False}):
            with self.subTest(link_settings=settings):
                if settings is not None:
                    self.cfg.memory['events'] = settings
                text = 'The sky cleared just before our door.'
                reply, status, _ = tools.invoke('hold', {'title': 'Walk', 'content': text, 'link_to': projection})
                self.assertEqual(status, '成功', reply)
                mid = reply.split('memory_id: ')[1].split()[0]
                self.assertEqual(self.memory.content_for(mid), text)
                self.assertEqual(tools.sidecar.get(mid)['links'], [projection])
                self.assertEqual(len(events.detail(event_id)['stages']), 1)

    def test_retired_event_switch_still_uses_timeline_without_calling_event_models(self):
        model = Mock(side_effect=AssertionError('the legacy switch did not allow model calls'))
        self.cfg.memory['events'] = {'enabled': False}
        tools = NativeMemoryTools(self.memory, model=model)
        result, status, _ = tools.invoke('hold', {'title': 'Lamp', 'content': 'I left the lamp upstairs.'})
        self.assertEqual(status, '成功', result)
        event = next(iter(tools.events.events()))
        result, status, _ = tools.invoke('memory_timeline', {'event_id': event})
        self.assertEqual(status, '成功', result)
        self.assertIn('the lamp upstairs', result)
        self.assertIsNone(tools.events.model)
        lookup, status, _ = tools.invoke('recall', {'query': 'old memory body'})
        self.assertEqual(status, '成功', lookup)
        self.assertIn('mem001', lookup)
        result, status, _ = tools.invoke('hold', {'title': 'Old note continued', 'content': 'A separate note.',
                                                  'link_to': 'mem001'})
        self.assertEqual(status, '成功', result)
        self.assertIn('It continues mem001.', result)
        self.assertEqual(len(tools.events.stages()), 1)
        model.assert_not_called()

    def test_committed_event_update_is_replayed_from_sqlite_after_receipt_write_fails(self):
        feature = ExperienceMemory(self.cfg, self.store, Budget(self.store), None,
                                   'fake/chat.jsonl', self.memory, load_settings({'enabled': True}))
        feature.events = EventMemory(self.memory, {'enabled': True})
        saved = feature.events.record('We thought the blue lamp had gone missing.', 'Blue lamp')
        mid = saved['memory_id']
        old = self.memory.content_for(mid)
        first = {'id': mid, 'text': 'The blue lamp had just been moved upstairs.'}
        key = 'chat:test-batch:' + mid
        append = self.store.append
        def interrupt(name, row):
            if name == feature.path and row.get('kind') == 'update':
                raise OSError('fictional interruption after DB commit')
            return append(name, row)
        with mock.patch.object(self.store, 'append', side_effect=interrupt):
            with self.assertRaises(OSError):
                feature._save_update(first, seen=old, source_key=key)
        self.assertFalse(any(row.get('kind') == 'update' for row in feature._events()))
        self.assertTrue(feature.events.revision_recorded(key))
        self.assertEqual(feature._save_update({**first, 'text': 'A reworded answer from another model call.'},
                                             seen=old, source_key=key), 'covered')
        self.assertEqual(self.memory.content_for(mid), first['text'])
        self.assertEqual(len(feature.events.story.read_ledger('event-revision')), 1)
        self.assertEqual(feature._save_update(first, seen=old, source_key=key), 'covered')
        self.assertEqual([(row['source_key'], row['memory_id']) for row in feature._events()
                          if row.get('kind') == 'update'], [(key, mid)])


    def test_late_user_edit_wins_inside_the_same_brain_transaction(self):
        feature = ExperienceMemory(self.cfg, self.store, Budget(self.store), None,
                                   'fake/chat.jsonl', self.memory, load_settings({'enabled': True}))
        old = self.memory.content_for('mem001')
        trace = self.memory.call
        def edit_first(name, args, **kwargs):
            trace('trace_mem', {'bucket_id': 'mem001', 'content': 'Lan edited just before the write'})
            return trace(name, args, **kwargs)

        with mock.patch.object(self.memory, 'call', side_effect=edit_first):
            self.assertEqual(feature._save_update({'id': 'mem001', 'text': 'older model draft'}, seen=old, source_key='late-edit'), 'changed')
        self.assertEqual(self.memory.content_for('mem001'), 'Lan edited just before the write')
        self.assertFalse(any(row.get('kind') == 'update' for row in feature._events()))


class BrowseByDateTests(unittest.TestCase):
    def test_a_date_without_keywords_gives_that_days_overview(self):
        rows = long_talk(DAY1) + long_talk('2026-11-13')
        text, found = search_chat(rows, None, since=DAY1, until=DAY1)
        self.assertTrue(found)
        self.assertIn('40 messages', text)
        self.assertNotIn('2026-11-13 ', text.split('\n', 1)[1])
        text, found = search_chat(rows, [], since='2026-11-01', until='2026-11-02')
        self.assertFalse(found)
        self.assertFalse(search_chat(rows, [])[1])


class RecoveryRegressionTests(Fixture):
    def test_context_clips_overlong_entry_and_keeps_update_without_in_window_entry(self):
        self.memory.items['m_old'] = {'title': 'Earlier walk', 'content': 'Walked by the pier in the rain.'}
        self.memory.items['m_big'] = {'title': 'Huge note', 'content': 'word ' * 600}
        self.memory.items['m_upd'] = {'title': 'Resolved title', 'content': 'Later updated note without entry.'}
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'entry', 'memory_id': 'm_old', 'title': 'Earlier walk', 'time': f'{DAY1}T09:00:00+08:00'})
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'update', 'memory_id': 'm_upd', 'time': f'{DAY1}T10:00:00+08:00'})
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'entry', 'memory_id': 'm_big', 'title': 'Huge note', 'time': f'{DAY1}T11:00:00+08:00'})
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        content = self.feature.context()['content']
        self.assertIn('Huge note', content)
        self.assertIn('Earlier walk', content)
        self.assertIn('Later updated note without entry.', content)
        self.assertLessEqual(len(content), len(content.split('\n', 1)[0]) + 1 + self.feature.settings['recent_chars'])


if __name__ == '__main__':
    unittest.main()
