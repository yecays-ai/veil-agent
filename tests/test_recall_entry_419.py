"""Recall across tool steps, history trimming and chat restarts."""
import re
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from test_recall_budget_419 import (
    CAT_STAGES,
    ChatAssemblyFixture,
    message_text,
    native_chat_tools,
)

from tests.chat_fixture import _text_message, _tool_message
from veil.brain.memory_native import NativeMemoryTools
from veil.chat.request_context import TurnContext
from veil.chat.turn import TurnState
from veil.core.veil_agent import Store


class ToolFollowUpTests(ChatAssemblyFixture, unittest.TestCase):
    def test_recall_depth_and_continuation(self):
        # A late turning point in a story that fits on its own.
        story = 'Apricot ' + 'x' * 1510 + ' I was proud of us. ' + 'y' * 299
        self.rows = {f'jar{i}': {'title': f'Jar {i}', 'content': story} for i in range(10)}
        _, _, memory = self.build(30000)
        native, tools = native_chat_tools(memory)
        page, state, _ = tools.invoke('recall', {'query': 'apricot'})
        self.assertEqual(state, '成功', page)
        self.assertIn(story, page)
        self.assertLessEqual(len(page.encode()), 8192)
        ids = re.findall(r'Memory ID: (\w+)', page)
        self.assertEqual(page.completed_ids, set(ids))
        offset = int(re.search(r'next_offset: (\d+)', page)[1])
        self.assertEqual(offset, len(ids))
        self.assertNotIn(f'jar{offset}', memory.surfaced_versions)
        more, _, _ = tools.invoke('recall', {'query': 'apricot', 'offset': offset, 'limit': 1})
        self.assertIn(f'Memory ID: jar{offset}', more)
        self.assertIn(story, more)
        self.assertIn(f'next_offset: {offset + 1}', more)
        scan, _, _ = tools.invoke('recall', {'query': 'apricot', 'limit': 8})
        self.assertEqual(scan.count('Memory ID:'), 8)
        self.assertFalse(scan.complete_read)
        self.assertLessEqual(len(scan.encode()), native.max_result_bytes)
        self.assertEqual(native.invoke('recall', {'query': 'apricot', 'limit': 33})[1], '成功')
        for invalid in (0, -1, True, '1'):
            self.assertEqual(native.invoke('recall', {'query': 'apricot', 'limit': invalid})[1], '被拒绝')

    def test_continues_search_from_offered_offset_then_reads_a_late_hit(self):
        self.rows = {f'jar{i}': {'title': f'Jar {i}', 'content': f'Apricot jar number {i}.'} for i in range(10)}
        chat, model, memory = self.build(30000)
        chat.opening_pending = False
        chat.cfg.tools['max_steps'] = 4
        _, chat.tools = native_chat_tools(memory)
        pages = []

        def respond(messages, **kwargs):
            results = [m['content'] for m in messages if m['role'] == 'tool']
            if not results:
                schema = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == 'recall')
                self.assertIn('offset', schema['parameters']['properties'])
                self.assertIn('limit', schema['parameters']['properties'])
                return _tool_message(('find', 'recall', {'query': 'apricot', 'limit': 2})), 100, 10, 0
            last = results[-1]
            if len(results) <= 2:
                if len(results) == 1:
                    self.assertIn('next_offset: 2', last)
                pages.extend(re.findall(r'Memory ID: (\w+)', last))
                if match := re.search(r'next_offset: (\d+)', last):
                    return _tool_message(('more', 'recall', {'query': 'apricot', 'offset': int(match[1])})), 100, 10, 0
                return _tool_message(('read', 'read_memory', {'memory_id': pages[-1]})), 100, 10, 0
            self.assertIn(self.rows[pages[-1]]['content'], last)
            return _text_message('Found the jar.'), 100, 10, 0

        model.side_effect = respond
        chat.send('Check the pantry', message_id='pantry')
        self.assertCountEqual(pages, self.rows)
        self.assertEqual(model.call_count, 4)

    def test_tight_request_resumes_at_first_unseen_hit(self):
        for limit in (9500, 11000):
            with self.subTest(limit=limit):
                self._resume_tight_page(limit)

    def _resume_tight_page(self, limit):
        self.rows = {f'jar{i}': {'title': f'Jar {i}', 'content': f'Apricot jar number {i}. ' * 120} for i in range(10)}
        chat, model, memory = self.build(limit)
        chat.opening_pending = False
        chat.cfg.tools['max_steps'] = 4
        _, chat.tools = native_chat_tools(memory)
        seen, complete = [], set()

        def respond(messages, **kwargs):
            pages = [m['content'] for m in messages if m['role'] == 'tool']
            if not pages:
                return _tool_message(('first', 'recall', {'query': 'apricot'})), 100, 10, 0
            ids = re.findall(r'Memory ID: (\w+)', pages[-1])
            self.assertTrue(ids)
            self.assertFalse(set(ids).intersection(seen))
            seen.extend(ids)
            complete.update(k for k in ids if self.rows[k]['content'] in pages[-1])
            if len(pages) == 1:
                self.assertLess(len(ids), 8)
                cursor = int(re.search(r'next_offset: (\d+)', pages[-1])[1])
                self.assertEqual(cursor, len(ids))
                return _tool_message(('next', 'recall', {'query': 'apricot', 'offset': cursor})), 100, 10, 0
            self.assertEqual(ids[0], f'jar{len(seen) - len(ids)}')
            return _text_message('Found the next jar.'), 100, 10, 0

        model.side_effect = respond
        chat.send('Check the pantry', message_id='tight')
        self.assertEqual({k for k, revision in memory.surfaced_versions.items() if revision}, complete)
        self.assertTrue(set(memory.surfaced_versions) <= set(seen))

    def test_another_tool_in_the_same_batch_can_shorten_the_page_again(self):
        self.rows = {f'jar{i}': {'title': f'Jar {i}', 'content': 'Apricot jar. ' * 200} for i in range(10)}
        _, _, memory = self.build(11000)
        native = NativeMemoryTools(memory)
        raw, state, _ = native.invoke('recall', {'query': 'apricot', 'limit': 8})
        ctx = TurnContext('', role='peter', cfg=SimpleNamespace(provider={'max_input_tokens': 1600}),
                          memory=None, history=[], observed_ratio=1.0, opening_turn=False, turn=TurnState(), memory_query=None)
        ctx.bind_tool_loop(Mock())
        ctx.request_size = lambda _: sum(len(m['content']) for m in ctx.messages)
        ctx.append_tool_result('page', SimpleNamespace(result=raw, state=state), 'recall', [])
        self.assertIn('next_offset: 2', ctx.messages[0]['content'])
        ctx.append_tool_result('other', SimpleNamespace(result='x' * 900, state='成功'), 'my_log', [])
        page = ctx.messages[0]['content']
        self.assertEqual(re.findall(r'Memory ID: (\w+)', page), ['jar0'])
        self.assertIn('next_offset: 1', page)

    def test_main_model_gets_association_clue_and_reads_the_middle(self):
        self.rows = {f'jar{i}': {'title': f'Jar {i}', 'content': f'Apricot jar {i}.', 'vector': [1, 0, 0]} for i in range(8)}
        self.rows['ribbon'] = {'title': 'Kitchen ribbon', 'content': 'Yellow fruit. ' * 80 +
                               'I changed my mind.' + ' The sun rose.' * 80, 'vector': [1, 0.1, 0]}
        chat, model, memory = self.build(30000)
        chat.opening_pending = False
        memory.set_association_enabled(True)
        memory.recall_settings['excerpt_chars'] = 300  # Exercise continuation even when the default can fit the full story.
        memory.retrieval_settings.update(weight_vector=0, weight_keyword=1)
        _, chat.tools = native_chat_tools(memory)

        def respond(messages, **kwargs):
            sent = message_text(messages)
            if model.call_count == 1:
                self.assertNotIn('I changed my mind.', sent)
                schema = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == 'read_memory')
                self.assertIn('memory_id', schema['parameters']['required'])
                self.assertIn('bucket_id', schema['description'])
                key = re.search(r'\[bucket_id:([^\]]+)\][^\n]*\(excerpt: read_memory\)', sent)[1]
                return _tool_message(('detail', 'read_memory', {'memory_id': key})), 100, 10, 0
            self.assertIn('I changed my mind.', sent)
            return _text_message('I remember changing my mind.'), 100, 10, 0

        model.side_effect = respond
        chat.send('apricot', message_id='fruit')
        self.assertIn('ribbon', memory.last_recall_debug['lifecycle']['received'])
        self.assertEqual(model.call_count, 2)

    def test_a_large_tool_result_does_not_push_out_the_memory_or_the_recent_exchange(self):
        self.seed_history()
        chat, model, memory = self.build(9000)
        first = _tool_message(('call-1', 'case_the_lab', {'operation': 'hash', 'path': 'lab/x.txt'}))
        final = _text_message('Done with the fictional file.')
        model.side_effect = [(first, 100, 20, 0), (final, 120, 5, 0)]
        from veil.tools.tool_access import ToolBinding, ToolDirectory
        schema = SimpleNamespace(name='case_the_lab', description='Read one lab file.',
                                 inputSchema={'type': 'object', 'properties': {'path': {'type': 'string'}}})
        chat.tools = ToolDirectory([ToolBinding(
            lambda: [schema], lambda *args: ('BIG-RESULT ' + 'Z' * 30000, '成功', 'lab/x.txt'),
            lambda n, a: a['path'])])
        chat.send("你还记得第一次挑视频 video 那次吗", message_id='tool-q')
        self.assertGreaterEqual(len(model.call_args_list), 2)
        second = model.call_args_list[-1].args[0]
        joined = message_text(second)
        self.assertIn('[bucket_id:', joined)                 # memory still in the follow-up request
        self.assertIn('是灯的事情让你累了', joined)            # recent exchange still present
        tool_results = [message.get('content') or '' for message in second
                        if message['role'] == 'tool']
        self.assertEqual(1, len(tool_results))
        self.assertIn('BIG-RESULT', tool_results[0])
        self.assertGreater(tool_results[0].count('Z'), 0)
        self.assertLess(tool_results[0].count('Z'), 30000)     # real result survived, trimmed
        self.assertTrue(chat.turn.memory_refs)
        self.assertEqual(chat.turn.memory_kinds, memory.last_context_kinds)
        self.assertTrue(set(chat.turn.memory_refs) <= memory.surfaced_versions.keys())
        self.assertTrue(memory.last_memory_budget)


class ToolReadThroughChatTests(ChatAssemblyFixture, unittest.TestCase):
    def test_single_character_survives_unbroken_text_in_chat_and_active_search(self):
        self.rows = {'long': {'title': 'Outing', 'vector': [1, 0, 0],
                              'content': '前面的一些细节' * 180 + '她把那只猫带回了家' + '后面的一些细节' * 180}}
        chat, model, memory = self.build(6500)
        chat.send('那只猫呢？', message_id='cat')
        self.assertIn('她把那只猫带回了家', message_text(model.call_args.args[0]))
        native = NativeMemoryTools(memory, max_result_bytes=230)
        self.assertIn('她把那只猫带回了家', native.invoke('recall', {'query': '猫'})[0])

    def test_middle_match_reaches_chat(self):
        self.rows = {'trip': {'title': 'Kyoto', 'vector': [1, 0, 0],
                              'content': '我记得天气很好。' + '出发了。' * 170 + '\n\n她选了振袖。\n\n' + '回家了。' * 170}}
        chat, model, memory = self.build(30000)
        chat.send('你还记得那件振袖吗？', message_id='trip')
        sent = message_text(model.call_args.args[0])
        self.assertIn('她选了振袖。', sent)
        self.assertIn('trip', chat.turn.memory_refs)

    def _send_similar_experiences(self, pinned):
        self.rows = {
            'early': {'title': 'First picnic', 'created': '2026-10-11T09:00:00',
                      'content': 'Oct 11: I loved our picnic by the river.', 'vector': [1, 0, 0]},
            'later': {'title': 'Second picnic', 'created': '2026-11-18T09:00:00',
                      'content': 'Nov 18: I regretted our picnic by the river.', 'vector': [1, 0.001, 0],
                      'pinned': pinned},
        }
        from veil.brain.storage import brain_events

        def add_events(db):
            for key, row in self.rows.items():
                brain_events.upsert_event(db, {'event_id': 'picnic-' + key, 'memory_id': key,
                                               'title': row['title'], 'story': row['content'], 'status': 'open',
                                               'first_at': row['created'], 'story_source': 'final-import'})

        chat, model, memory = self.build(30000)
        memory.brain_authority.write_event_rows(add_events)
        chat.send('How did I feel about the picnic by the river?', message_id='picnic')
        sent = message_text(model.call_args.args[0])
        self.assertCountEqual(chat.turn.memory_refs, self.rows)
        self.assertCountEqual([it['event'] for it in memory.last_recall_debug['items']], ['picnic-early', 'picnic-later'])
        for key, row in self.rows.items():
            self.assertEqual(sent.count(row['content']), 1, key)
        self.assertNotIn('same_event', str(memory.last_recall_debug['dropped']))

    def test_chat_receives_both_similar_experiences(self):
        self._send_similar_experiences(False)

    def test_chat_receives_both_when_the_later_experience_is_pinned(self):
        self._send_similar_experiences(True)

    def test_search_keeps_each_database_row_even_when_a_body_quotes_another_id(self):
        self.rows = {
            'a': {'title': 'Observatory window', 'content': 'We saw a comet.'},
            'b': {'title': 'Observatory telescope',
                  'content': 'I copied the notation:\n\n[bucket_id:a] a quotation, not another hit.'},
        }
        chat, model, memory = self.build(30000)
        chat.opening_pending = False
        chat.send('observatory window telescope', message_id='search-example')
        sent = '\n'.join(m['content'] for m in model.call_args.args[0] if m['role'] == 'system')
        self.assertCountEqual(memory.last_context_refs, ['a', 'b'])
        self.assertIn('[bucket_id:a] Observatory window\nWe saw a comet.', sent)
        self.assertIn(self.rows['b']['content'], sent)


    def test_chat_receives_the_pointer_calls_timeline_and_answers_with_the_ending(self):
        self.rows = CAT_STAGES
        chat, model, memory = self.build(30000)
        chat.opening_pending = False
        from veil.brain.storage.brain_authority import Sidecar
        sidecar = Sidecar(memory.store, 'peter', memory.budget.clock)
        for left, right in (('s2', 's1'), ('s3', 's2'), ('s4', 's3')):
            sidecar.link(left, right)
        from contextlib import closing

        from veil.brain.storage import brain_events, brain_writer

        with closing(brain_writer.connect_write(memory.brain_authority.db_path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            brain_events.upsert_event(db, {'event_id': 'cat', 'memory_id': 's2', 'title': 'The cat',
                                         'story': '', 'status': 'open', 'first_at': '2026-10-01T20:00:00',
                                         'last_at': '2026-10-20T20:00:00'})
            for index, key in enumerate(('s1', 's2', 's3', 's4'), 1):
                brain_events.upsert_stage(db, {
                    'stage_id': f'st{index}', 'event_id': 'cat', 'at': f'2026-10-0{index}T20:00:00',
                    'text': self.rows[key]['content'], 'state': 'committed',
                }, index)
            brain_writer.apply_digest(db)
        # Only the middle stage is a search hit. The ending must arrive through the tool.
        memory.cfg.memory['events'] = {'enabled': True}
        memory.cfg.memory.setdefault('recall', {})['association_enabled'] = False
        native, chat.tools = native_chat_tools(memory)
        final = _text_message('It ended with the cat living with us.')
        requests = []

        def reply(messages, **kwargs):
            requests.append([dict(message) for message in messages])
            if len(requests) == 1:
                offered = {item['function']['name'] for item in kwargs.get('tools') or []}
                self.assertIn('memory_timeline', offered)
                event = re.search(r'\[event_id:([^\]]+)\]', message_text(messages))[1]
                return _tool_message(('timeline-1', 'memory_timeline', {'event_id': event})), 100, 20, 0
            return final, 120, 5, 0

        model.side_effect = reply
        chat.send('misunderstanding', message_id='read-through')
        self.assertGreaterEqual(len(model.call_args_list), 2)
        first_request = message_text(requests[0])
        self.assertIn('[event_id:cat]', first_request)
        self.assertIn('[bucket_id:s2]', first_request)
        self.assertIn('cat', first_request)
        self.assertNotIn(self.rows['s4']['content'], first_request)
        chat.tools.invoke.assert_called_once()
        self.assertEqual(('memory_timeline', {'event_id': 'cat'}), chat.tools.invoke.call_args.args[:2])
        tool_results = [message['content'] for message in requests[-1] if message['role'] == 'tool']
        self.assertEqual(1, len(tool_results))
        self.assertNotIn('unavailable', tool_results[0])
        for row in self.rows.values():
            self.assertIn(row['content'], tool_results[0])
        second_request = message_text(requests[-1])
        self.assertIn('the cat now lives with us and sleeps on the windowsill', second_request)
        self.assertIn('she explained she had gone to buy a carrier', second_request)
        self.assertEqual(memory.last_context_refs, ['s2'])
        ref = memory.last_context_refs[0]
        exact, state, _ = native.invoke('read_memory', {'memory_id': ref})
        self.assertEqual(state, '成功', exact)
        self.assertIn(self.rows[ref]['content'], exact)


class RealChatRestartSequenceTests(ChatAssemblyFixture, unittest.TestCase):
    def test_followup_keeps_the_prior_clue_alongside_a_literal_word_collision(self):
        self.rows = {'whale': {'title': '窗台陶瓷', 'content': '陶瓷蓝鲸托起了一座小小图书馆。'},
                     'sand': {'title': '修理日志', 'content': '我在修收音机，当时调台没反应。沙丘是它的牌子。'},
                     'passport': {'title': '出差证件清单', 'content': '护照有效期到九月，换发在市政厅。'},
                     'cat': {'title': '领养当天', 'content': '橘猫喜欢抱着它的毯子。'},
                     'tool': {'title': '小项目', 'content': '这个 MCP 让桌宠会跳舞。'}}
        chat, model, memory = self.build(10000)
        chat.send('陶瓷蓝鲸')
        chat.send('那我当时是什么反应？')
        self.assertEqual(memory.last_recall_debug['retrieval'].get('previous_candidate'), 'whale')
        self.assertIn('[bucket_id:whale]', message_text(model.call_args.args[0]))
        for question, key in [('换个话题，护照什么时候到期？', 'passport'), ('护照有效期呢？', 'passport'), ('橘猫喜欢吃什么？', 'cat'), ('mcp 更新情况？', 'tool')]:
            chat.send('陶瓷蓝鲸')
            chat.send(question)
            self.assertNotIn('previous_candidate', memory.last_recall_debug['retrieval'])
            text = message_text(model.call_args.args[0])
            self.assertIn(f'[bucket_id:{key}]', text)
            self.assertNotIn('[bucket_id:whale]', text)

    def test_topic_switch_history_trim_return_and_new_chat_memory(self):
        self.seed_history(rounds=20)
        chat, model, memory = self.build(9000, cooldown=3)
        first = chat.send('video night brass lamp', message_id='seq-1')
        self.assertTrue(first)
        self.assertTrue(memory.last_context_refs)
        from veil.system.request_snapshots import for_request
        steps = for_request(chat.store.root, chat.cfg.id, chat.turn.request_id)['steps']
        self.assertTrue(steps[0]['trim_note'], 'the long conversation must actually trim history')

        body = 'The silverleaf film was about brass refining. Its ending was a paper compass.'
        saved, state, _ = NativeMemoryTools(memory).invoke('hold', {'title': 'Silverleaf film', 'content': body})
        self.assertEqual(state, '成功', saved)
        memory_id = saved.memory_receipt[0]
        chat.send('那我当时是什么反应？', message_id='seq-2')
        self.assertTrue(memory.last_recall_debug['retrieval']['previous_candidate'])
        self.assertIn('[bucket_id:', message_text(model.call_args.args[0]))
        self.assertTrue(memory.last_context_refs)
        chat.send('今天吃什么', message_id='seq-3')
        self.assertEqual(memory.last_context_refs, [])
        chat.send('video night brass lamp', message_id='seq-4')
        self.assertTrue(memory.last_context_refs)
        chat.mcp_services.close()
        memory.__exit__(None, None, None)

        # Reopen the store without repopulating it. Search and exact read must find Peter's own write.
        self.store = Store(self.root / 'data')
        chat2, _, memory2 = self.build(9000, cooldown=3, seed=False)
        native = NativeMemoryTools(memory2)
        found, state, _ = native.invoke('recall', {'query': 'silverleaf'})
        self.assertEqual(state, '成功', found)
        self.assertIn(f'[Memory ID: {memory_id} |', found)
        exact, state, _ = native.invoke('read_memory', {'memory_id': memory_id})
        self.assertEqual(state, '成功', exact)
        self.assertIn(body, exact)
        chat2.send('还记得 video night 那次吗', message_id='seq-5')
        self.assertTrue(memory2.last_context_refs)
        self.assertIsNotNone(memory2.last_memory_budget)

    def test_english_followup_recalls_prior_clue_as_full_context_not_truncated_association(self):
        long_tail = 'the final shelf held a tiny brass astrolabe'
        whale_body = (
            'The ceramic blue whale sat beside the quiet reading table where we stacked notebooks every evening. '
            + 'We kept catalog cards tucked behind each wooden rail, numbering every single shelf carefully. ' * 3
            + f'At the end of the night we noticed {long_tail}.'
        )
        self.assertGreater(len(whale_body), 350)
        self.rows = {
            'whale': {'title': 'Window Ceramic', 'content': whale_body},
            'noise': {'title': 'Bridge Walk', 'content': 'We stood by the bridge and then the bell rang.'},
            'passport': {'title': 'Travel Papers', 'content': 'Passport renewal is due in September at city hall.'},
        }
        chat, model, memory = self.build(10000)
        chat.send('ceramic blue whale')
        chat.send('and then?')
        self.assertEqual(memory.last_recall_debug['retrieval'].get('previous_candidate'), 'whale')
        injected = message_text(model.call_args.args[0])
        self.assertIn('[bucket_id:whale]', injected)
        self.assertIn(long_tail, injected)
        self.assertNotIn('(Possible association)', injected)
        whale_item = next(it for it in memory.last_recall_debug['items'] if it['id'] == 'whale')
        self.assertEqual(whale_item['source'], 'followup')
        self.assertTrue(whale_item['complete'])

        from veil.server.chat_timeline import message_memory

        chat.send('why?')
        self.assertEqual(memory.last_recall_debug['retrieval'].get('previous_candidate'), 'whale')
        self.assertIn(long_tail, message_text(model.call_args.args[0]))
        reply = next(row for row in reversed(chat.store.read(chat.path)) if row.get('role') == 'assistant')
        _, labels = message_memory(SimpleNamespace(chat=chat), reply['message_id'])
        self.assertEqual(labels['whale'], '追问延续')

        chat.send('ceramic blue whale')
        chat.send('when does my passport expire?')
        self.assertNotIn('previous_candidate', memory.last_recall_debug['retrieval'])
        switched = message_text(model.call_args.args[0])
        self.assertIn('[bucket_id:passport]', switched)
        self.assertNotIn('[bucket_id:whale]', switched)

    def test_an_unmatched_message_does_not_turn_the_last_subject_into_a_followup(self):
        self.rows = {'moon': {'title': 'Moon', 'content': 'The telescope arrived.'}}
        chat, model, memory = self.build(10000)
        for query in ('抱抱我', '我好累', '不聊了', 'I miss you', '嗯', 'okay'):
            chat.send('Moon')
            chat.send(query)
            self.assertNotEqual(memory.last_recall_debug['retrieval'].get('previous_kind'), 'followup')
            text = message_text(model.call_args.args[0])
            if '[bucket_id:moon]' in text:
                self.assertIn('(Possible association)', text)

    def test_chinese_followup_keeps_full_prior_memory_without_association_downgrade(self):
        long_tail = '最后我们把蓝鲸摆在了窗台最左边的木架上'
        whale_body = (
            '陶瓷蓝鲸托起了一座小小图书馆，那晚我们把每本旧书的书脊都仔细擦了一遍，又按颜色重新排好。' * 8
            + long_tail + '。'
        )
        self.assertGreater(len(whale_body), 350)
        self.rows = {
            'whale': {'title': '窗台陶瓷', 'content': whale_body},
            'noise': {'title': '晚饭闲聊', 'content': '当时聊完之后后来大家就各自回家了。'},
        }
        chat, model, memory = self.build(10000)
        chat.send('陶瓷蓝鲸')
        chat.send('后来呢？')
        self.assertEqual(memory.last_recall_debug['retrieval'].get('previous_candidate'), 'whale')
        injected = message_text(model.call_args.args[0])
        self.assertIn('[bucket_id:whale]', injected)
        self.assertIn(long_tail, injected)
        self.assertNotIn('(Possible association)', injected)
        whale_item = next(it for it in memory.last_recall_debug['items'] if it['id'] == 'whale')
        self.assertEqual(whale_item['source'], 'followup')
        self.assertTrue(whale_item['complete'])

    def test_english_punctuation_and_substrings_do_not_hide_the_prior_topic(self):
        self.rows = {
            'whale': {'title': 'Ceramic blue whale', 'content': 'A quiet library.'},
            'noise': {'title': 'Kitchen notes', 'content': "My friend didn't use the hall cup this weekend."},
        }
        chat, _, memory = self.build(10000)
        for query in ("what’s next?", "why didn't it?", "how did it end?", "tell me all about it", "what came up?"):
            with self.subTest(query=query):
                chat.send('ceramic blue whale')
                chat.send(query)
                self.assertEqual(memory.last_recall_debug['retrieval'].get('previous_candidate'), 'whale')
                self.assertIn('whale', chat.turn.memory_refs)

    def test_followup_skips_recalled_filler_and_source_wrappers(self):
        self.rows = {
            'whale': {'title': '窗台陶瓷', 'content': '陶瓷蓝鲸托起了一座小小图书馆。'},
            'desk': {'title': 'Desktop setup', 'content': 'Desktop monitor layout and cable notes.'},
        }
        chat, model, memory = self.build(10000)
        chat.send('陶瓷蓝鲸')
        chat.send('嗯')
        for row in chat.model_history_events:
            if row.get('role') == 'user':
                row['source'] = 'desktop'
        chat.history = [
            {'role': 'user', 'content': '[2026-04-10 10:00] [from desktop] 陶瓷蓝鲸'},
            {'role': 'user', 'content': '[2026-04-10 10:01] [from desktop] 嗯'},
            {'role': 'user', 'content': '[2026-04-10 10:01] [from desktop] [Message recalled]'},
        ]
        chat.model_history_events.append({
            'role': 'user', 'content': 'desktop monitor', 'source': 'desktop',
            'recalled': True, 'time': memory.budget.clock(),
        })
        chat.send('后来呢？')
        self.assertEqual(memory.last_recall_debug['retrieval'].get('previous_candidate'), 'whale')
        self.assertEqual(memory.last_recall_debug['retrieval'].get('previous_kind'), 'followup')
        injected = message_text(model.call_args.args[0])
        self.assertIn('[bucket_id:whale]', injected)
        self.assertNotIn('[bucket_id:desk]', injected)

    def test_greetings_and_stale_turns_do_not_drag_in_previous_topic(self):
        self.rows = {'whale': {'title': '窗台陶瓷', 'content': '陶瓷蓝鲸托起了一座小小图书馆。'}}
        chat, _, memory = self.build(10000)
        chat.send('陶瓷蓝鲸')
        for greeting in ('早安', '早上好呀', '在吗？', 'good morning', 'hi!'):
            with self.subTest(greeting=greeting):
                chat.send(greeting)
                self.assertNotIn('previous_candidate', memory.last_recall_debug['retrieval'])

        memory.context(
            '后来呢？',
            include_opening=False,
            recent=[{'role': 'user', 'content': '陶瓷蓝鲸', 'time': '2026-01-01T00:00:00+08:00'}],
        )
        self.assertNotIn('previous_candidate', memory.last_recall_debug['retrieval'])

    def test_vague_bilingual_followup_phrases_stay_full_followup(self):
        self.rows = {'whale': {'title': 'Ceramic blue whale', 'content': '陶瓷蓝鲸和 ceramic blue whale 的后续进展。'}}
        chat, model, memory = self.build(10000)
        for query in ('and then', 'why', 'Is it getting better?', 'Any update on that?', '那件事后来结果怎么样了？', '现在情况如何？'):
            with self.subTest(query=query):
                chat.send('ceramic blue whale')
                chat.send(query)
                self.assertEqual(memory.last_recall_debug['retrieval'].get('previous_candidate'), 'whale')
                self.assertEqual(memory.last_recall_debug['retrieval'].get('previous_kind'), 'followup')
                self.assertNotIn('(Possible association)', message_text(model.call_args.args[0]))

    def test_natural_association_runs_when_prior_candidate_is_already_surfaced(self):
        self.rows = {
            'whale': {'title': '窗台陶瓷', 'content': '陶瓷蓝鲸托起了一座小小图书馆。'},
            'lantern': {'title': '纸灯笼', 'content': '院子里的旧纸灯笼会在起风时轻轻晃动。'},
        }
        _, _, memory = self.build(10000)
        memory.recall_settings['association_enabled'] = True
        memory.context('陶瓷蓝鲸后来呢', include_opening=False, recent=[{'role': 'user', 'content': '陶瓷蓝鲸'}])
        self.assertEqual(memory.last_recall_debug['association']['sampled'], ['lantern'])
