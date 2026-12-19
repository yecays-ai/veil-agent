"""Ticket 419 review acceptance: tool follow-up context and read-through.

The tool path uses the real Chat/Memory assembly with a fake model and a fake tool result.
No network and no paid call.
"""
import copy
from types import SimpleNamespace
from unittest.mock import Mock
import unittest

from tests.test_free_reply import _text_message, _tool_message
from test_recall_budget_419 import ChatAssemblyFixture


class ToolFollowUpTests(ChatAssemblyFixture, unittest.TestCase):
    def test_a_large_tool_result_does_not_push_out_the_memory_or_the_recent_exchange(self):
        self.seed_history()
        chat, model, memory = self.build(9000)
        first = _tool_message(('call-1', 'lab_file_digest', {'path': 'lab/x.txt'}))
        final = _text_message('Done with the fictional file.')
        model.side_effect = [(first, 100, 20, 0), (final, 120, 5, 0)]
        files = SimpleNamespace(
            tools=[SimpleNamespace(name='lab_file_digest', description='Read one lab file.',
                                   inputSchema={'type': 'object', 'properties': {'path': {'type': 'string'}}})],
            description='Fictional Lab tool.', startup_notice=None, enabled=True, client=object(),
            capability_event=None, capability_event_model=None, capability_record=None,
            consume_capability_event=Mock())
        tools = SimpleNamespace(
            tools=files.tools, files=files, description=files.description,
            capability_event=None, capability_event_model=None, capability_record=None,
            consume_capability_event=Mock(),
            invoke=Mock(return_value=('BIG-RESULT ' + 'Z' * 30000, '成功', 'lab/x.txt')))
        chat.tools = tools
        chat.send("你还记得第一次挑视频 video 那次吗", message_id='tool-q')
        self.assertGreaterEqual(len(model.call_args_list), 2)
        second = model.call_args_list[-1].args[0]
        joined = '\n'.join(message.get('content') if isinstance(message.get('content'), str) else ''
                           for message in second)
        self.assertIn('[bucket_id:', joined)                 # memory still in the follow-up request
        self.assertIn('是灯的事情让你累了', joined)            # recent exchange still present
        tool_results = [message.get('content') or '' for message in second
                        if message['role'] == 'tool']
        self.assertEqual(1, len(tool_results))
        self.assertIn('BIG-RESULT', tool_results[0])
        self.assertGreater(tool_results[0].count('Z'), 0)
        self.assertLess(tool_results[0].count('Z'), 30000)     # real result survived, trimmed
        self.assertTrue(memory.last_memory_budget)


"""Ticket 419 second review: Chat tool-loop read-through and real Chat restart."""

from veil.brain.memory_native import NativeMemoryTools
from veil.core.veil_agent import Store


class ToolReadThroughChatTests(ChatAssemblyFixture, unittest.TestCase):
    def test_search_keeps_each_database_row_even_when_a_body_quotes_another_id(self):
        self.rows = {
            'a': {'title': 'Observatory window', 'content': 'We saw a comet.'},
            'b': {'title': 'Observatory telescope',
                  'content': 'I copied the notation:\n\n[bucket_id:a] a quotation, not another hit.'},
        }
        chat, model, memory = self.build(30000)
        self.addCleanup(memory.__exit__, None, None, None)
        memory.judge.close()
        memory.judge = None
        chat.opening_pending = False
        chat.send('observatory window telescope', message_id='search-example')
        sent = '\n'.join(m['content'] for m in model.call_args.args[0] if m['role'] == 'system')
        self.assertCountEqual(memory.last_context_refs, ['a', 'b'])
        self.assertIn('[bucket_id:a] Observatory window\nWe saw a comet.', sent)
        self.assertIn(self.rows['b']['content'], sent)


    def test_chat_receives_the_pointer_calls_timeline_and_answers_with_the_ending(self):
        self.rows = {
            's1': {'content': 'we met the stray cat at the station on a rainy night', 'title': 'The cat',
                   'created': '2026-10-01T20:00:00'},
            's2': {'content': 'I thought she had abandoned the cat because she left early', 'title': 'The misunderstanding',
                   'created': '2026-10-02T20:00:00'},
            's3': {'content': 'she explained she had gone to buy a carrier and we both cried',
                   'title': 'The correction', 'created': '2026-10-03T20:00:00'},
            's4': {'content': 'the cat now lives with us and sleeps on the windowsill',
                   'title': 'The result', 'created': '2026-10-20T20:00:00'},
        }
        chat, model, memory = self.build(30000)
        chat.opening_pending = False
        from veil.brain.memory_sidecar import Sidecar
        sidecar = Sidecar(memory.store, 'peter', memory.budget.clock)
        for left, right in (('s2', 's1'), ('s3', 's2'), ('s4', 's3')):
            sidecar.link(left, right)
        from contextlib import closing
        from veil.brain.storage import brain_events, brain_writer

        with closing(brain_writer.connect_write(memory.brain_authority.db_path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            brain_events.upsert_event(db, {'event_id': 'cat', 'memory_id': 's2', 'title': 'The cat',
                                         'story': '', 'status': 'open', 'first_at': '2026-10-01T20:00:00',
                                         'last_at': '2026-10-20T20:00:00'}, commit=False, ensure=False)
            for index, key in enumerate(('s1', 's2', 's3', 's4'), 1):
                brain_events.upsert_stage(db, {
                    'stage_id': f'st{index}', 'event_id': 'cat', 'at': f'2026-10-0{index}T20:00:00',
                    'text': self.rows[key]['content'], 'state': 'committed',
                }, index, commit=False, ensure=False)
            brain_writer.apply_digest(db)
        # Only the middle stage is a search hit. The ending must arrive through the tool.
        memory.judge.close()
        memory.judge = None
        memory.cfg.memory['events'] = {'enabled': True}
        memory.cfg.memory.setdefault('recall', {})['association_enabled'] = False
        native = NativeMemoryTools(memory)
        first = _tool_message(('timeline-1', 'memory_timeline', {'event_id': 'cat'}))
        final = _text_message('It ended with the cat living with us.')
        requests = []

        def reply(messages, **kwargs):
            requests.append(copy.deepcopy(messages))
            if len(requests) == 1:
                offered = {item['function']['name'] for item in kwargs.get('tools') or []}
                self.assertIn('memory_timeline', offered)
                return first, 100, 20, 0
            return final, 120, 5, 0

        model.side_effect = reply
        chat.tools = SimpleNamespace(
            tools=native.tools, invoke=Mock(wraps=native.invoke), description='Native memory tools.',
            capability_event=None, capability_event_model=None, capability_record=None,
            consume_capability_event=Mock())
        chat.send('misunderstanding', message_id='read-through')
        self.assertGreaterEqual(len(model.call_args_list), 2)
        first_request = '\n'.join(
            message.get('content') if isinstance(message.get('content'), str) else ''
            for message in requests[0])
        self.assertIn('memory_timeline', first_request)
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
        second_request = '\n'.join(
            message.get('content') if isinstance(message.get('content'), str) else ''
            for message in requests[-1])
        self.assertIn('the cat now lives with us and sleeps on the windowsill', second_request)
        self.assertIn('she explained she had gone to buy a carrier', second_request)
        self.assertEqual(memory.last_context_refs, ['s2'])
        ref = memory.last_context_refs[0]
        exact, state, _ = native.invoke('memory_read', {'memory_id': ref})
        self.assertEqual(state, '成功', exact)
        self.assertIn(self.rows[ref]['content'], exact)


class RealChatRestartSequenceTests(ChatAssemblyFixture, unittest.TestCase):
    def test_topic_switch_history_trim_return_and_new_chat_memory(self):
        self.seed_history(rounds=20)
        chat, _, memory = self.build(9000, cooldown=3)
        first = chat.send('video night brass lamp', message_id='seq-1')
        self.assertTrue(first)
        self.assertTrue(memory.last_context_refs)
        self.assertTrue(chat.trim_note, 'the long conversation must actually trim history')

        body = 'The silverleaf film was about brass refining. Its ending was a paper compass.'
        saved, state, _ = NativeMemoryTools(memory).invoke('hold', {'title': 'Silverleaf film', 'content': body})
        self.assertEqual(state, '成功', saved)
        memory_id = saved.split('memory_id: ')[1].split()[0]
        for index, unrelated in enumerate(('那我当时是什么反应？', '今天吃什么'), 2):
            chat.send(unrelated, message_id=f'seq-{index}')
            self.assertEqual(memory.last_context_refs, [])
        chat.send('video night brass lamp', message_id='seq-4')
        self.assertTrue(memory.last_context_refs)
        chat.mcp_services.close()
        memory.__exit__(None, None, None)

        # Reopen the store without repopulating it. Search and exact read must find Peter's own write.
        self.store = Store(self.root / 'data')
        chat2, _, memory2 = self.build(9000, cooldown=3, seed=False)
        self.addCleanup(memory2.__exit__, None, None, None)
        self.addCleanup(chat2.mcp_services.close)
        native = NativeMemoryTools(memory2)
        found, state, _ = native.invoke('breath_search', {'query': 'silverleaf'})
        self.assertEqual(state, '成功', found)
        self.assertIn(f'[Memory ID: {memory_id} |', found)
        exact, state, _ = native.invoke('memory_read', {'memory_id': memory_id})
        self.assertEqual(state, '成功', exact)
        self.assertIn(body, exact)
        chat2.send('还记得 video night 那次吗', message_id='seq-5')
        self.assertTrue(memory2.last_context_refs)
        self.assertIsNotNone(memory2.last_memory_budget)
