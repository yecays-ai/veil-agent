"""Ticket 354 fixture: fake clock, three fictional days of chat, fake model, fake Ombre; no paid calls.

Covers: volume first then time; a quiet day writes nothing; the model may keep nothing; only visible chat
text reaches the model (no recalled messages, cards or tool rows); only new messages are read; a changed
attitude is appended with its date and the old wording stays; quotes and secrets are dropped; the daily
ceiling; Lan's switch stops both writing and injection; a deleted entry leaves the context; and the notes
sit after the cached prefix and before the history."""
import json
import tempfile
import unittest
from unittest.mock import Mock
from unittest import mock
from decimal import Decimal
from pathlib import Path

from tests.timeline_support import without_time
from veil.core.agent_types import BudgetExceeded, UserError
import test_native_memory
from veil.chat.chat_search import search_chat
from veil.brain.experience_memory import COST_CATEGORY, ExperienceMemory, load_settings
from veil.core.veil_agent import Budget, Character, Chat, Store

DAY1 = '2026-11-12'
PROVIDER = {'model': 'fake', 'max_input_tokens': 60000, 'input_cny_per_million': 2,
            'output_cny_per_million': 8, 'cached_input_cny_per_million': 1}


class FakeOmbre:
    """The slice of memory_agent.Memory this feature uses."""

    def context_visible(self, hits):
        return [(key, text) for key, text in hits if self.refresh_visibility(key)]

    def experience_candidates(self, keys, *, events):
        from veil.brain.storage.brain_read import BrainRead
        with BrainRead(self.db) as reader:
            return {
                key: {'id': key, 'title': self.items[key]['title'], 'text': self.items[key]['content'],
                      'written': '', 'whole': True, 'rewritten_times': self.version_counts.get(key, 0),
                      'full_chars': len(self.items[key]['content']), 'stages': self.stages.get(key, [])}
                for key in keys if self.refresh_visibility(key) and not reader.state(key)['locked']
            }

    def __init__(self):
        self.items, self.calls, self.hidden = {}, [], set()
        self.stages = {}
        self.searches, self.found = [], []   # library search: queries asked, ids it returns

    def begin_write(self, args):
        return f'op{len(self.calls)}', None

    def call(self, name, args, *, write_operation=None, search_rows=False):
        if name == 'breath_search':
            self.searches.append(args['query'])
            assert search_rows
            return [{'id': key, 'title': self.items[key]['title'], 'body': self.items[key]['content']}
                    for key in self.found]
        self.calls.append((name, dict(args)))
        if name == 'hold':
            memory_id = f'm{len(self.items) + 1}'
            self.items[memory_id] = {'title': args['title'], 'content': args['content']}
            return f'新建→{memory_id}'
        self.items[args['bucket_id']]['content'] = args['content']
        return 'ok'

    @staticmethod
    def created_id(text):
        return text.split('→', 1)[1]

    def record_native(self, args, text):
        return '新建'

    def record_native_update(self, memory_id, content):
        pass

    def raw_content_for(self, memory_id):
        item = self.items.get(memory_id)
        return None if item is None else f'---\nid: {memory_id}\n---\n{item["content"]}'

    def content_for(self, memory_id, refresh=False):
        item = self.items.get(memory_id)
        return None if item is None else item['content']

    def refresh_visibility(self, memory_id):
        return memory_id in self.items and memory_id not in self.hidden

    def hidden_ids(self):
        return set(self.hidden)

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
        from veil.brain.storage.brain_authority_init import initialize
        initialize(self.store.root / 'fake' / 'brain.db')
        self.ombre = FakeOmbre()
        self.ombre.db = self.store.root / 'fake' / 'brain.db'
        self.ombre.event_memory = lambda model: self._event_stub(model)

        self.ombre.version_counts = {}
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
        from veil.brain.event_memory import EventMemory
        from veil.brain.experience_memory import experience_cap
        from veil.brain.memory_sidecar import Sidecar
        self.ombre.store, self.ombre.cfg = self.store, self.cfg
        sidecar = Sidecar(self.store, self.cfg.id, self.budget.clock)
        return EventMemory(self.ombre, model=model, sidecar=sidecar, budget=self.budget,
                           cost_category='experience_memory',
                           daily_cap=lambda: experience_cap(self.store, 'fake/experience-memory.json', None))

    def make(self, **overrides):
        return ExperienceMemory(self.cfg, self.store, self.budget, self.model, 'fake/chat.jsonl', self.ombre,
                                load_settings({'enabled': True, **overrides}))

    def add(self, rows):
        for item in rows:
            self.store.append('fake/chat.jsonl', item)

    def reply(self, entries=(), updates=()):
        self.replies.append(json.dumps({'entries': list(entries), 'updates': list(updates)}, ensure_ascii=False))

    def sent(self, index=-1):
        return json.loads(self.requests[index][-1]['content'])


class TriggerTests(Fixture):
    def test_background_tick_records_failure_before_digest_without_sending(self):
        self.feature._ensure_recovery_ledger = Mock(side_effect=OSError('synthetic unreadable drafts'))
        self.feature.tick()
        last = self.feature.status()['last']
        self.assertEqual(last['kind'], 'error')
        self.assertIn('后台循环未完成', last['detail'])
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

    def test_a_day_without_chat_writes_nothing(self):
        self.clock[0] = f'{DAY1}T23:55:00+08:00'
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.requests, [])

    def test_a_dozen_lines_wait_and_then_too_little_is_never_sent(self):
        self.add([row(DAY1, '10:00', 'user', '早', 'u'), row(DAY1, '10:01', 'assistant', '早呀', 'a')])
        self.clock[0] = f'{DAY1}T23:55:00+08:00'
        self.assertEqual(self.feature.run_if_due(), 'not_due')  # under floor_chars even at day end
        self.assertEqual(self.requests, [])

    def test_enough_chat_waits_until_they_go_quiet(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T10:45:00+08:00'   # last message 10:38, seven minutes ago
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.clock[0] = f'{DAY1}T11:15:00+08:00'
        self.reply([{'title': '她想换记忆系统', 'text': '11月12日上午 Lan 说想把我的记忆整个换掉，我没同意，觉得这想法有点怪。'}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(self.ombre.items['m1']['title'], '她想换记忆系统')

    def test_a_small_chat_is_only_looked_at_when_the_day_closes(self):
        self.add([row(DAY1, '15:00', 'user', '今天去看了牙医，' + '有点疼' * 40, 'u'),
                  row(DAY1, '15:01', 'assistant', '回来好好休息。' + '别吃硬的' * 30, 'a')])
        self.clock[0] = f'{DAY1}T20:00:00+08:00'
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.clock[0] = f'{DAY1}T23:40:00+08:00'
        self.reply()   # he decides it is not worth keeping
        self.assertEqual(self.feature.run_if_due(), 'skipped')
        self.assertEqual(self.ombre.items, {})
        self.assertEqual(self.feature.run_if_due(), 'not_due')   # and it is not asked again

    def test_leftover_from_yesterday_is_handled_after_midnight(self):
        self.add([row(DAY1, '23:50', 'user', '睡前说一下，' + '明天要早起' * 30, 'u'),
                  row(DAY1, '23:58', 'assistant', '好，早点睡。' + '晚安' * 60, 'a')])
        self.clock[0] = '2026-11-13T00:20:00+08:00'
        self.reply()
        self.assertEqual(self.feature.run_if_due(), 'skipped')


class InputTests(Fixture):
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
                  row(DAY1, '10:51', 'assistant', '另一条', 'own2', autonomy_run_id='r2')])
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply()
        self.feature.run_if_due()
        messages = self.sent()['messages']
        marked = [m for m in messages if 'sent_on_your_own' in m]
        self.assertEqual([m['sent_on_your_own'] for m in marked],
                         ['after: the garden island game', 'during one of your autonomous wakes'])
        self.assertEqual(len(marked), 2)  # ordinary chat lines carry no mark
        self.assertIn('sent_on_your_own', self.requests[0][1]['content'])

    def test_only_new_messages_are_read_next_time(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': '她想换记忆系统', 'text': '11月12日 Lan 想换掉我的记忆，我没同意。'}])
        self.feature.run_if_due()
        self.add(long_talk('2026-11-13', 14))
        self.clock[0] = '2026-11-13T16:00:00+08:00'
        self.reply()
        self.feature.run_if_due()
        self.assertTrue(all(m['time'].startswith('2026-11-13') for m in self.sent()['messages']))
        self.assertEqual([e['id'] for e in self.sent()['earlier_entries']], ['m1'])

    def test_first_run_does_not_reread_old_history(self):
        self.add(long_talk('2026-11-01'))
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply()
        self.feature.run_if_due()
        self.assertTrue(all(m['time'].startswith(DAY1) for m in self.sent()['messages']))

    def test_a_single_long_message_is_split_and_not_marked_done_early(self):
        body = 'A fictional long message. ' + ('细节 ' * 6000) + 'TAIL-UNIQUE'
        self.add([row(DAY1, '10:00', 'user', body, 'u-long')])
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        runs = 0
        while runs < 8 and self.feature.due():
            self.reply()
            self.feature.run_if_due()
            runs += 1
        self.assertLess(runs, 8)
        self.assertEqual(self.feature.pending(), [])
        sent_text = ''.join(message['text'] for request in self.requests
                            for message in json.loads(request[-1]['content'])['messages'])
        self.assertEqual(sent_text.count('细节'), 6000)          # every chunk reached the model
        self.assertIn('TAIL-UNIQUE', sent_text)
        checkpoints = [row for row in self.store.read('fake/experience-memory.jsonl')
                       if row.get('kind') == 'checkpoint']
        self.assertEqual(checkpoints[-1]['through_message_id'], '12-u-long')

    def test_a_long_backlog_is_taken_in_bounded_pieces(self):
        self.add(long_talk(DAY1) * 5)
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply()
        self.feature.run_if_due()
        self.assertLessEqual(sum(len(m['text']) for m in self.sent()['messages']), 12000)
        self.assertEqual(self.feature.due(), 'volume')   # the rest is still waiting


class WritingTests(Fixture):
    def first_entry(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': '她想换记忆系统', 'text': '11月12日上午 Lan 想把我的记忆整个换掉，我没同意，觉得这想法有点怪。'}])
        self.feature.run_if_due()

    def test_a_changed_mind_rewrites_the_entry_and_the_old_version_is_kept(self):
        # Ticket 363: an update is the whole entry rewritten (Lan 2026-11-15), not a dated line appended.
        self.first_entry()
        self.add(long_talk('2026-11-20', 14))
        self.clock[0] = '2026-11-20T16:00:00+08:00'
        rewritten = '11月18日蓝想改记忆系统，我起初觉得这想法有点怪；20日看了她做的样子以后改主意了，现在觉得还蛮不错的。'
        self.reply(updates=[{'id': 'm1', 'text': rewritten}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(self.ombre.items['m1']['content'], rewritten)
        self.assertEqual(len(self.ombre.items), 1)
        self.assertEqual(self.ombre.calls[-1][0], 'trace')
        self.assertEqual(self.ombre.calls[-1][1]['bucket_id'], 'm1')
        self.assertEqual(self.ombre.calls[-1][1]['content'], rewritten)

    def test_lans_edit_made_while_the_model_was_thinking_is_not_overwritten(self):
        self.first_entry()
        self.add(long_talk('2026-11-20', 14))
        self.clock[0] = '2026-11-20T16:00:00+08:00'
        self.reply(updates=[{'id': 'm1', 'text': '11月18日到20日，我对记忆系统改了主意。'}])
        ombre, replies = self.ombre, self.replies

        class EditFirst(list):
            def pop(self, index=-1):
                ombre.items['m1']['content'] = 'Lan 改的：11月18日的事。'
                return replies.pop(index)
        self.replies = EditFirst()
        checkpoints_before = sum(row.get('kind') == 'checkpoint'
                                 for row in self.store.read('fake/experience-memory.jsonl'))
        with self.assertRaises(UserError):
            self.feature.run_if_due()
        self.assertEqual(self.ombre.items['m1']['content'], 'Lan 改的：11月18日的事。')
        ledger = self.store.read('fake/experience-memory.jsonl')
        self.assertEqual(sum(row.get('kind') == 'checkpoint' for row in ledger), checkpoints_before)
        self.assertTrue(any(row.get('kind') == 'update-conflict' for row in ledger))
        self.assertTrue(self.feature.pending())

    def test_a_memory_he_saved_himself_is_found_and_rewritten_instead_of_saving_a_new_one(self):
        # 2026-11-15 Lan: the KYC story already had a memory, so the next part goes into it, not beside it.
        self.ombre.items['kyc'] = {'title': 'CC', 'content': '11月13日 Lan 给我接了 CC，两天后以为挂了就删了。'}
        self.ombre.found = ['kyc']
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        story = '11月13日 Lan 给我接了 CC，两天后以为挂了就删了；结果删完 KYC 又过了，又恢复了。我有点哭笑不得。'
        self.reply(updates=[{'id': 'kyc', 'text': story}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertTrue(self.ombre.searches)
        self.assertIn('kyc', [item['id'] for item in self.sent()['earlier_entries']])
        self.assertEqual(self.ombre.items['kyc']['content'], story)
        self.assertEqual(len(self.ombre.items), 1)                      # nothing new saved beside it

    def test_a_long_old_memory_is_shown_whole_before_a_rewrite(self):
        # Ticket 421: the tidy must not rewrite the whole memory from its first 1200 characters.
        body = '11月15日 ' + ('工具抽屉里的旧东西。' * 700) + '旧结尾事实。'
        self.assertGreater(len(body), 6000)
        self.ombre.items['long'] = {'title': 'drawers', 'content': body}
        self.ombre.found = ['long']
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        updated = '11月15日 我把工具放进了新抽屉。' + ('后来每天都会拉开看一次。' * 120) + '新结尾事实。'
        self.reply(updates=[{'id': 'long', 'text': updated}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        shown = self.sent()['earlier_entries'][0]
        self.assertEqual(shown['text'], body)
        self.assertEqual(shown['full_chars'], len(body))
        self.assertNotIn('text_truncated', shown)
        self.assertEqual(self.ombre.items['long']['content'], updated)
        self.assertIn('新结尾事实', self.ombre.items['long']['content'])

    def test_an_update_blocked_by_a_lock_is_applied_after_unlock(self):
        # Cubic review of 421: a draft kept because Lan locked the memory must not become unreachable.
        self.ombre.items['m1'] = {'title': 'lamp', 'content': '11月12日的旧正文。'}
        self.ombre.found = ['m1']
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'

        def locking_model(messages, **kwargs):
            self.feature.sidecar.set_locked('m1', True)   # she locks it while the model is thinking
            return (json.dumps({'entries': [], 'updates': [{'id': 'm1', 'text': '11月12日的新正文，灯还在床边。'}]},
                               ensure_ascii=False), 1800, 150, 0)
        self.feature.model = locking_model
        self.assertIn(self.feature.run_if_due(), ('written', 'skipped'))
        self.assertEqual(self.ombre.items['m1']['content'], '11月12日的旧正文。')
        deferred = [row for row in self.feature.recovery_items() if row.get('deferred')]
        self.assertEqual([(row['memory_id'], row['status']) for row in deferred], [('m1', 'pending')])
        self.feature.sidecar.set_locked('m1', False)
        self.feature.run_if_due()
        self.assertEqual(self.ombre.items['m1']['content'], '11月12日的新正文，灯还在床边。')
        self.assertEqual(self.feature.recovery_items()[0]['status'], 'recovered')

    def test_a_successful_update_retry_does_not_rewrite_the_same_memory(self):
        self.ombre.items['m1'] = {'title': 'lamp', 'content': 'old'}
        self.assertTrue(self.feature._save_update({'id': 'm1', 'text': 'new'}, 'old', 'chat:batch:m1'))
        calls = len(self.ombre.calls)
        self.assertTrue(self.feature._save_update({'id': 'm1', 'text': 'new'}, 'old', 'chat:batch:m1'))
        self.assertEqual(len(self.ombre.calls), calls)

    def test_one_broken_deferred_update_does_not_block_the_next_one(self):
        self.ombre.items.update({'m1': {'title': 'one', 'content': 'old one'},
                                 'm2': {'title': 'two', 'content': 'old two'}})
        self.add(long_talk(DAY1))
        for memory_id, old, new in (('m1', 'old one', 'new one'), ('m2', 'old two', 'new two')):
            self.store.append('fake/experience-memory.jsonl', {
                'kind': 'deferred-update', 'memory_id': memory_id, 'seen': old, 'text': new,
                'deferred_key': f'chat:batch:{memory_id}', 'message_ids': [long_talk(DAY1)[0]['message_id']], 'time': self.clock[0]})
        original = self.feature._save_update

        def fail_first(update, seen=None, source_key='', source=None):
            if update['id'] == 'm1':
                raise UserError('fictional failure')
            return original(update, seen, source_key)

        with mock.patch.object(self.feature, '_save_update', side_effect=fail_first):
            self.assertEqual(self.feature._recover_pending()['written'], 1)
        self.assertEqual(self.ombre.items['m1']['content'], 'old one')
        self.assertEqual(self.ombre.items['m2']['content'], 'new two')

    def test_an_applied_deferred_update_is_not_applied_again(self):
        self.add(long_talk(DAY1))
        self.ombre.items['m1'] = {'title': 'lamp', 'content': 'old'}
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'deferred-update', 'memory_id': 'm1', 'seen': 'old', 'text': 'new',
            'deferred_key': 'chat:batch:m1', 'message_ids': [long_talk(DAY1)[0]['message_id']], 'time': self.clock[0]})
        self.assertEqual(self.feature._recover_pending()['written'], 1)
        calls = len(self.ombre.calls)
        self.assertEqual(self.feature._recover_pending()['written'], 0)
        self.assertEqual(len(self.ombre.calls), calls)

    def test_a_legacy_deferred_draft_without_its_source_version_never_overwrites(self):
        self.ombre.items['m1'] = {'title': 'lamp', 'content': 'Lan edited this'}
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'deferred-update', 'memory_id': 'm1', 'text': 'old automatic draft',
            'deferred_key': 'legacy:m1', 'time': self.clock[0]})
        self.assertEqual(self.feature._recover_pending()['written'], 0)
        self.assertEqual(self.ombre.items['m1']['content'], 'Lan edited this')
        self.assertEqual(self.feature.recovery_items()[0]['status'], 'archived')

    def test_a_deferred_version_conflict_is_recorded_and_not_retried(self):
        self.add(long_talk(DAY1))
        self.ombre.items['m1'] = {'title': 'lamp', 'content': 'Lan edited this'}
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'deferred-update', 'memory_id': 'm1', 'seen': 'old text', 'text': 'automatic draft',
            'deferred_key': 'chat:changed:m1', 'message_ids': [long_talk(DAY1)[0]['message_id']], 'time': self.clock[0]})
        self.assertEqual(self.feature._recover_pending()['written'], 0)
        self.assertEqual(self.feature._recover_pending()['written'], 0)
        self.assertEqual(self.ombre.items['m1']['content'], 'Lan edited this')
        self.assertEqual(self.feature.recovery_items()[0]['last_error'], 'target changed since the draft')

    def test_locked_memories_are_not_offered_and_overlong_ones_only_to_continue(self):
        # Ticket 368: a memory too long to be read whole may be continued but never rewritten from a clipped view.
        self.ombre.items['locked'] = {'title': 'a', 'content': '她改过并锁定的一条。'}
        self.ombre.items['long'] = {'title': 'b', 'content': '账' * 70000 + '结尾'}
        self.ombre.found = ['locked', 'long']
        self.feature.sidecar.set_locked('locked', True)
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': '后来', 'text': '11月13日又有了新的进展，我记着。', 'continues': 'long'}],
                   updates=[{'id': 'long', 'text': '想用一小段把两千字的旧账重写掉'}])
        self.feature.run_if_due()
        offered = self.sent()['earlier_entries']
        self.assertEqual([item['id'] for item in offered], ['long'])
        self.assertTrue(offered[0]['too_long_to_rewrite'])
        self.assertTrue(offered[0]['text'].endswith('结尾'))
        self.assertTrue(offered[0]['text_truncated'])
        self.assertEqual(self.ombre.items['long']['content'], '账' * 70000 + '结尾')   # not rewritten
        new = self.ombre.items['m3']                                         # the continuation was saved
        self.assertEqual(new['title'], '后来')
        self.assertIn('long', self.feature.sidecar.get('m3')['links'])

    def test_the_model_sees_how_often_a_memory_was_rewritten_and_its_other_stages(self):
        self.ombre.items['a'] = {'title': '围巾', 'content': '11月1日说起围巾。'}
        self.ombre.found = ['a']
        self.ombre.stages['a'] = [{'id': 'b', 'title': '围巾后来'}]
        self.ombre.items['b'] = {'title': '围巾后来', 'content': '后来织好了。'}
        self.ombre.version_counts['a'] = 1
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply()
        self.feature.run_if_due()
        offered = {item['id']: item for item in self.sent()['earlier_entries']}
        self.assertEqual(offered['a']['rewritten_times'], 1)
        self.assertEqual(offered['a']['stages'], [{'id': 'b', 'title': '围巾后来'}])
        self.assertIn('b', offered)                       # the other stage is offered too, not only the hit

    def test_a_memory_he_saved_himself_lately_is_offered_even_if_the_search_misses_it(self):
        # 11-15: Peter saved "tool drawers" himself at 09:16; the tidying found nothing and saved it again at 11:30.
        self.ombre.items['drawers'] = {'title': 'tool drawers', 'content': '11月15日上午我把工具放进了新的抽屉。'}
        self.feature.sidecar._add('drawers', 'source', via='hold', time=f'{DAY1}T08:00:00+08:00')
        self.ombre.items['old'] = {'title': 'x', 'content': '很久以前自己存的。'}
        self.feature.sidecar._add('old', 'source', via='hold', time='2026-09-01T08:00:00+08:00')
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply(updates=[{'id': 'drawers', 'text': '11月15日上午我把工具放进新抽屉，下午又被绊了一脚。'}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual([item['id'] for item in self.sent()['earlier_entries']], ['drawers'])
        self.assertEqual(len(self.ombre.items), 2)                       # nothing new saved beside it
        self.assertIn('下午又被绊了一脚', self.ombre.items['drawers']['content'])

    def fixes(self, *pairs):
        self.replies.append(json.dumps({'fixes': [{'ref': ref, 'text': text} for ref, text in pairs]}, ensure_ascii=False))

    def test_a_good_first_draft_is_saved_at_once_even_if_its_words_match_another_memory(self):
        # Ticket 368 (Lan 11-16): what the first answer decided stands; nothing asks again about a draft that is fine.
        self.ombre.items['kept'] = {'title': 'drawers', 'content': '我自己存的：新抽屉。'}
        self.ombre.found = ['kept']
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': '被绊了', 'text': '我被新抽屉绊了一下。', 'continues': 'kept'}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.feature.sidecar.get('m2')['links'], ['kept'])

    def test_a_long_later_stage_is_saved_whole_and_stays_linked(self):
        # Ticket 421: no 600-character cap; a real development is kept whole, not cut into a fragment.
        self.ombre.items['old'] = {'title': 'drawers', 'content': '11月15日我把工具放进了新抽屉。'}
        self.ombre.found = ['old']
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        long_text = '后来我被新抽屉绊了三次。' + '长' * 650
        self.reply([{'title': '被绊了', 'text': long_text, 'continues': 'old'}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(len(self.requests), 1)                    # no shortening round at all
        self.assertEqual(self.ombre.items['m2']['content'], long_text)
        self.assertEqual(self.feature.sidecar.get('m2')['links'], ['old'])

    def test_a_fix_cannot_change_what_the_first_answer_decided(self):
        self.ombre.items['old'] = {'title': 'drawers', 'content': '11月15日我把工具放进了新抽屉。'}
        self.ombre.found = ['old']
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        quoted = '她把 password: hunter2secret 告诉我了。'
        self.reply([{'title': '被绊了', 'text': quoted, 'continues': 'old'}])
        self.replies.append(json.dumps({'fixes': [{'ref': 'd0', 'text': '短了。', 'continues': 'other', 'title': 'x',
                                                     'id': 'old'}], 'updates': [{'id': 'old', 'text': '改旧的'}]}))
        self.feature.run_if_due()
        self.assertEqual(self.ombre.items['old']['content'], '11月15日我把工具放进了新抽屉。')   # not rewritten
        self.assertEqual(self.ombre.items['m2'], {'title': '被绊了', 'content': '短了。'})
        self.assertEqual(self.feature.sidecar.get('m2')['links'], ['old'])

    def test_a_long_rewrite_is_saved_whole(self):
        self.ombre.items['kyc'] = {'title': 'CC', 'content': '11月13日 Lan 给我接了 CC。'}
        self.ombre.found = ['kyc']
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        long_text = '11月13日 Lan 给我接了 CC。' + '账' * 610
        self.reply(updates=[{'id': 'kyc', 'text': long_text}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(self.ombre.items['kyc']['content'], long_text)
        self.assertEqual(len(self.ombre.items), 1)

    def test_a_draft_that_copies_the_chat_is_fixed_once(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        quoted = '她把 password: hunter2secret 告诉我了。'
        self.reply([{'title': '照抄', 'text': quoted}])
        self.fixes(('d0', '11月12日她又提了要换掉记忆系统，我还是不同意。'))
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertIn('secret', self.sent()['drafts'][0]['problem'])
        self.assertEqual(self.ombre.items['m1']['content'], '11月12日她又提了要换掉记忆系统，我还是不同意。')

    def test_a_text_still_copying_the_chat_after_the_first_fix_gets_one_more_try(self):
        # Ticket 386: fixes that still had a real problem were dropped; ticket 421 removes the length cap but
        # keeps the quote rule, so this uses a copied stretch instead of an over-long draft.
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        quoted = '她把 password: hunter2secret 告诉我了。'
        self.reply([{'title': '照抄', 'text': quoted}])
        self.fixes(('d0', quoted))
        self.fixes(('d0', '三次被新抽屉绊了。'))
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(len(self.requests), 3)
        self.assertIn('secret', self.sent()['drafts'][0]['problem'])
        self.assertEqual(self.ombre.items['m1']['content'], '三次被新抽屉绊了。')

    def test_a_good_draft_is_saved_while_the_flawed_one_beside_it_is_fixed(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        quoted = '她把 password: hunter2secret 告诉我了。'
        self.reply([{'title': '好的', 'text': '11月12日聊了换记忆系统，我没同意。'}, {'title': '照抄', 'text': quoted}])
        self.fixes(('d0', '短一点的另一件事。'))
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(sorted(item['content'] for item in self.ombre.items.values()),
                         sorted(['11月12日聊了换记忆系统，我没同意。', '短一点的另一件事。']))

    def test_when_the_fix_comes_back_empty_or_fails_the_good_draft_stays_and_the_failure_is_reported(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        quoted = '她把 password: hunter2secret 告诉我了。'
        self.reply([{'title': '好的', 'text': '11月12日聊了换记忆系统，我没同意。'}, {'title': '照抄', 'text': quoted}])
        self.fixes(('d0', ''))
        self.replies.append('not json')
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual([item['content'] for item in self.ombre.items.values()], ['11月12日聊了换记忆系统，我没同意。'])
        last = self.store.read('fake/experience-memory.jsonl')[-1]
        self.assertEqual(last['dropped'], 1)
        self.assertEqual(last['unfixed'], [{'title': '照抄', 'problem': last['unfixed'][0]['problem']}])
        self.assertIn('empty', last['unfixed'][0]['problem'])

    def test_still_flawed_after_the_tries_it_is_not_saved_and_is_reported(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        quoted = '她把 password: hunter2secret 告诉我了。'
        self.reply([{'title': '照抄', 'text': quoted}])
        self.fixes(('d0', quoted))
        self.fixes(('d0', quoted))
        self.assertEqual(self.feature.run_if_due(), 'skipped')
        self.assertEqual(self.ombre.items, {})
        last = self.store.read('fake/experience-memory.jsonl')[-1]
        self.assertEqual((last['dropped'], last['unfixed'][0]['title']), (1, '照抄'))
        self.assertIn('secret', last['unfixed'][0]['problem'])
        reviews = [row for row in self.store.read('fake/experience-memory.jsonl')
                   if row.get('kind') == 'manual-review']
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]['items'][0]['draft'], quoted)

    def test_a_memory_saved_before_the_sidecar_noted_saves_is_found_by_its_creation_time(self):
        self.ombre.items['early'] = {'title': 'drawers', 'content': '11月15日上午我把工具放进了新抽屉。'}
        from contextlib import closing
        from veil.brain.storage.brain_writer import connect_write, create_memory
        with closing(connect_write(self.ombre.db)) as db:
            create_memory(db, {'id': 'early', 'created': f'{DAY1}T09:00:00+08:00',
                               'body': self.ombre.items['early']['content']})
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply()
        self.feature.run_if_due()
        self.assertEqual([item['id'] for item in self.sent()['earlier_entries']], ['early'])

    def test_an_unknown_continues_id_is_ignored_and_the_entry_is_still_saved(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': '新事', 'text': '11月12日聊了新的事。', 'continues': 'invented'}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(self.feature.sidecar.get('m1')['links'], [])

    def test_a_failed_library_search_still_lets_the_entry_be_written(self):
        def broken(name, args, *, write_operation=None, original=self.ombre.call):
            if name == 'breath_search':
                raise RuntimeError('search down')
            return original(name, args, write_operation=write_operation)
        self.ombre.call = broken
        self.first_entry()
        self.assertEqual(len(self.ombre.items), 1)

    def test_legitimate_quote_is_saved_while_secrets_and_unknown_targets_are_dropped(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        quoted = '11月12日她原话说：“我想把你的记忆系统整个换掉”，我记下了她当时的想法和我的判断。'
        self.reply([{'title': '原话与理解', 'text': quoted},
                    {'title': '密码', 'text': '她把 password: hunter2secret 告诉我了。'}],
                   updates=[{'id': 'not-mine', 'text': '改别人的记忆'}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(len(self.ombre.items), 1)
        self.assertEqual(self.ombre.items['m1']['content'], quoted)
        self.assertEqual(self.store.read('fake/experience-memory.jsonl')[-1]['dropped'], 2)

    def test_a_broken_reply_changes_nothing_and_is_retried_later(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.replies.append('I would rather not.')
        with self.assertRaises(Exception):
            self.feature.run_if_due()
        self.assertEqual(self.ombre.items, {})
        self.assertEqual(self.feature.due(), 'volume')
        self.assertEqual(self.feature.status()['last']['kind'], 'error')

    # --- ticket 386: a thinking model that used the whole output limit, and what is kept when a run fails ----
    def failure_rows(self):
        return self.store.read('fake/experience-memory-failures.jsonl')

    def test_a_reply_cut_off_while_thinking_is_asked_again_without_thinking_and_saved(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.replies.append(('', 'length'))
        self.reply([{'title': '换记忆系统', 'text': '上午蓝想把我的记忆系统整个换掉，我没同意。'}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(len(self.ombre.items), 1)
        self.assertEqual(self.kwargs[0]['max_tokens'], 8000)
        self.assertNotIn('thinking', self.kwargs[0])           # the first try thinks as the model is set
        self.assertEqual(self.kwargs[1]['thinking'], 'disabled')
        self.assertTrue(self.kwargs[0]['detail'])
        last = self.store.read('fake/experience-memory.jsonl')[-1]
        self.assertEqual((last['kind'], last['retried_without_thinking']), ('checkpoint', 1))
        rows = self.failure_rows()
        self.assertEqual([(r['stage'], r['what'], r['finish_reason'], r['completion_tokens']) for r in rows],
                         [('first', 'cut_off', 'length', 3000)])
        self.assertEqual(self.feature.status()['last']['retried_without_thinking'], 1)

    def test_paid_malformed_reply_backs_off_when_repair_is_refused(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        request = Mock(side_effect=[('unusable', 'stop', 12), BudgetExceeded('no repair budget')])
        with mock.patch.object(self.feature, '_request', request):
            with self.assertRaises(UserError):
                self.feature.run_if_due()
        self.assertEqual(request.call_count, 2)
        self.assertEqual(self.feature.status()['last']['kind'], 'error')
        self.assertEqual(self.feature.retry_at().isoformat(), f'{DAY1}T12:30:00+08:00')
        self.assertEqual(self.ombre.items, {})

    def test_format_repair_drops_the_invalid_reply_if_it_would_exceed_the_model_limit(self):
        from veil.core.facts import estimate_request_tokens

        messages = [{'role': 'user', 'content': '{"messages": []}'}]
        repair = self.feature._format_repair_messages(messages, '', ('entries', 'updates'))
        limit = estimate_request_tokens(repair)
        self.cfg.provider['max_input_tokens'] = limit
        self.replies.append('unusable draft. ' * 130)
        self.reply()
        self.assertEqual(json.loads(self.feature._call_model(messages)), {'entries': [], 'updates': []})
        self.assertEqual(self.requests, [messages, repair])
        self.assertLessEqual(estimate_request_tokens(self.requests[-1]), limit)

    def test_a_reply_cut_off_twice_says_so_keeps_both_and_waits_longer_each_time(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.replies += [('{"entries":[{"title":"半', 'length'), ('', 'length')]
        with self.assertRaises(Exception):
            self.feature.run_if_due()
        self.assertEqual(self.ombre.items, {})
        status = self.feature.status()
        self.assertIn('思考用完了字数', status['last']['detail'])
        self.assertEqual(status['retry_at'], f'{DAY1}T12:30+08:00')
        rows = self.failure_rows()
        self.assertEqual([r.get('thinking') for r in rows], [None, 'disabled'])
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
        self.reply()
        self.assertEqual(self.feature.run_if_due(), 'skipped')
        self.assertIsNone(self.feature.status()['retry_at'])   # a finished run starts the count again

    def test_a_retry_cut_off_inside_its_outer_object_is_not_taken_for_an_empty_answer(self):
        # Review of 386: '{"entries":[{"title":..,"text":..}' parses to the complete inner object only.
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.replies += [('', 'length'), ('{"entries":[{"title":"新事","text":"一段有效记忆。"}', 'length')]
        with self.assertRaises(Exception):
            self.feature.run_if_due()
        self.assertEqual(self.feature.due(), 'volume')                   # the chat is still waiting, not marked done
        self.assertEqual(self.feature.status()['last']['kind'], 'error')

    def test_after_a_cut_off_the_fixes_skip_thinking_and_an_unfixable_draft_keeps_its_text(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        quoted = '她把 password: hunter2secret 告诉我了。'
        self.replies.append(('', 'length'))
        self.reply([{'title': '照抄', 'text': quoted}])
        self.replies.append(json.dumps({'fixes': [{'ref': 'd0', 'text': quoted}]}))
        self.replies.append(json.dumps({'fixes': [{'ref': 'd0', 'text': quoted}]}))
        self.assertEqual(self.feature.run_if_due(), 'skipped')
        self.assertEqual(self.kwargs[2]['thinking'], 'disabled')
        self.assertEqual(self.kwargs[3]['thinking'], 'disabled')   # once cut off, the rest of the run skips thinking
        unfixed, = self.feature.recovery_items()
        self.assertEqual((unfixed['title'], unfixed['draft']), ('照抄', quoted))
        self.assertIn('secret', unfixed['problem'])
        self.assertFalse(any(r['what'] == 'unfixed_draft' for r in self.failure_rows()))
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
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.assertEqual(self.feature.run_if_due(), 'budget')
        self.assertEqual(self.requests, [])
        self.assertEqual(self.feature.due(), 'volume')   # the chat is still there for tomorrow

    def test_fix_request_checks_its_own_cost_against_daily_ceiling(self):
        self.feature = self.make(daily_budget_cny='0')
        with self.assertRaises(UserError):
            self.feature._request([{'role': 'user', 'content': 'draft'}], 'fix')
        self.assertEqual(self.requests, [])

    def test_cost_is_booked_under_its_own_category(self):
        self.first_entry()
        spent, _ = self.budget.category_totals('fake', None, COST_CATEGORY)
        self.assertGreater(spent, Decimal(0))
        self.assertIn('经历整理', self.budget.cost_lines()[0])


class ControlTests(Fixture):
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
        from veil.brain.event_memory import EventMemory

        self.cfg.memory = {'events': {'enabled': True}}
        self.ombre.cfg, self.ombre.store = self.cfg, self.store
        feature = self.make()
        requests = [{'role': 'user', 'content': 'Fictional story.'}]
        self.replies.append('First story.')

        def tidy(events, source):
            self.assertEqual(source, 'tidy')
            self.assertEqual(events._call_story_model(requests, 400)[0], 'First story.')
            feature.set_daily_budget(0)
            events._call_story_model(requests, 400)
            return 1

        with mock.patch.object(EventMemory, 'dream_pass', autospec=True, side_effect=tidy) as dream:
            self.assertEqual(feature._event_maintenance(), 1)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(sum(row.get('type') == 'reserve' for row in self.store.read('costs.jsonl')), 1)

    def write_one(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': '她想换记忆系统', 'text': '11月12日 Lan 想换掉我的记忆，我没同意。'}])
        self.feature.run_if_due()

    def test_switch_off_stops_writing_and_injection(self):
        self.write_one()
        self.assertIn('我没同意', self.feature.context()['content'])
        self.feature.set_enabled(False)
        self.assertIsNone(self.feature.context())
        self.add(long_talk('2026-11-13', 14))
        self.clock[0] = '2026-11-13T16:00:00+08:00'
        self.assertEqual(self.feature.run_if_due(), 'off')
        self.assertEqual(len(self.requests), 1)
        self.assertFalse(self.make().enabled())   # the switch survives a restart

    def test_default_is_off_without_the_setting(self):
        self.assertFalse(load_settings(None)['enabled'])
        with self.assertRaises(ValueError):
            load_settings({'enabld': True})

    def test_deleted_or_hidden_entry_leaves_the_context_and_cannot_be_updated(self):
        self.write_one()
        del self.ombre.items['m1']   # what the memory page's delete does
        self.clock[0] = f'{DAY1}T12:01:00+08:00'
        self.assertIsNone(self.feature.context())
        self.add(long_talk('2026-11-13', 14))
        self.clock[0] = '2026-11-13T16:00:00+08:00'
        self.reply(updates=[{'id': 'm1', 'text': '想把删掉的写回来。'}])
        self.assertEqual(self.feature.run_if_due(), 'skipped')
        self.assertEqual(self.sent()['earlier_entries'], [])
        self.assertEqual(self.ombre.items, {})

    def test_memory_edit_reaches_next_context_without_new_experience(self):
        self.write_one()
        self.assertIn('我没同意', self.feature.context()['content'])
        self.ombre.items['m1']['content'] = 'Later we agreed on a smaller change.'
        message = self.feature.context()['content']
        self.assertIn('Later we agreed on a smaller change.', message)
        self.assertNotIn('我没同意', message)

    def test_old_entries_leave_the_recent_block(self):
        self.write_one()
        self.clock[0] = '2026-11-16T12:00:00+08:00'
        self.assertIsNone(self.feature.context())
        self.assertIn('m1', self.ombre.items)   # still an ordinary memory, found by recall as before


class ChatPlacementTests(Fixture):
    def test_notes_follow_the_history_without_rewriting_its_prefix(self):
        self.cfg.memory = {'experience': {'enabled': True}}
        sent = []

        def chat_model(messages, **kwargs):
            sent.append([dict(m) for m in messages])
            return 'reply', 1000, 20, 800
        chat = Chat(self.cfg, self.store, self.budget, chat_model, self.ombre)
        self.assertIsNotNone(chat.experience)
        chat.send('one')
        self.ombre.items['m1'] = {'title': '她想换记忆系统', 'content': '11月12日 Lan 想换掉我的记忆，我没同意。'}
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

    def test_without_the_setting_nothing_is_created(self):
        chat = Chat(self.cfg, self.store, self.budget, self.model, self.ombre)
        self.assertIsNone(chat.experience)


class RealMemoryTests(unittest.TestCase):
    """The update path against real memory_agent.Memory (BrainAuthority SQLite)."""
    setUp = test_native_memory.MemoryToolGuardTests.setUp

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
        self.assertEqual(feature.run_if_due(), 'written')
        stored = self.memory.content_for('mem001', refresh=True)
        self.assertEqual('后来觉得还不错。', stored)
        self.assertIn('old memory body', self.memory._brain_read(lambda r: r.versions('mem001'))[0]['old_content'])
        receipt = next(r for r in feature._events() if r.get('kind') == 'update')
        self.assertEqual(receipt['source']['message_ids'], ['20-a0'])
        self.assertIn('后来觉得还不错', feature.context()['content'])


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
    def test_draft_coverage_only_reads_the_target_event(self):
        events = self.feature.events = Mock()
        events.stages.return_value = [{'source': {'message_ids': ['u1']}}]
        self.assertEqual(self.feature._message_coverage(['u1'], None), 0.0)
        events.stages.assert_not_called()
        self.assertEqual(self.feature._message_coverage(['u1', 'u2'], 'target'), 0.5)
        events.stages.assert_called_once_with('target')

    def test_a_normal_entry_draft_is_recovered_instead_of_failing_the_length_review(self):
        # A normal historical draft has no arbitrary character cap.
        item = {'kind': 'entry', 'title': 'The brass lamp', 'entry_index': 0,
                'draft': 'She polished the brass lamp until the table shook.',
                'source_key': 'k1', 'message_ids': ['u1'], 'covers': ['10:00', '10:02']}
        status, detail = self.feature._recover_item(item)
        self.assertEqual('recovered', status, detail)
        self.assertIn(detail['memory_id'], self.ombre.items)

    def test_context_clips_overlong_entry_and_keeps_update_without_in_window_entry(self):
        self.ombre.items['m_old'] = {'title': 'Earlier walk', 'content': 'Walked by the pier in the rain.'}
        self.ombre.items['m_big'] = {'title': 'Huge note', 'content': 'word ' * 600}
        self.ombre.items['m_upd'] = {'title': 'Resolved title', 'content': 'Later updated note without entry.'}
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
