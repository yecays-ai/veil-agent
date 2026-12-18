"""Ticket 419 review acceptance: tool follow-up context and read-through.

The tool path uses the real Chat/Memory assembly with a fake model and a fake tool result.
No network and no paid call.
"""
import copy
from types import SimpleNamespace
from unittest.mock import Mock
import unittest

from test_recall_budget_419 import ChatAssemblyFixture


class ToolFollowUpTests(ChatAssemblyFixture, unittest.TestCase):
    def test_a_large_tool_result_does_not_push_out_the_memory_or_the_recent_exchange(self):
        self.seed_history()
        chat, model, memory = self.build(9000)
        tool_call = SimpleNamespace(id='call-1', function=SimpleNamespace(
            name='lab_file_digest', arguments='{"path":"lab/x.txt"}'))
        first = SimpleNamespace(content=None, tool_calls=[tool_call],
            model_dump=lambda exclude_none=True: {'role': 'assistant', 'content': None,
                'tool_calls': [{'id': 'call-1', 'type': 'function', 'function': {
                    'name': 'lab_file_digest', 'arguments': '{"path":"lab/x.txt"}'}}]})
        final = SimpleNamespace(content='Done with the fictional file.', tool_calls=[],
            model_dump=lambda exclude_none=True: {'role': 'assistant',
                                                  'content': 'Done with the fictional file.'})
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
from veil.core.veil_agent import Chat, Store, load_character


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
        memory.judge = None
        original_call = memory.call

        def search_middle(name, args):
            if name == 'breath_search':
                return '[bucket_id:s2]\n' + self.rows['s2']['content']
            return original_call(name, args)

        memory.call = search_middle
        memory.cfg.memory['events'] = {'enabled': True}
        memory.cfg.memory.setdefault('recall', {})['association_enabled'] = False
        native = NativeMemoryTools(memory)
        tool_call = SimpleNamespace(id='timeline-1', function=SimpleNamespace(
            name='memory_timeline', arguments='{"event_id": "cat"}'))
        first = SimpleNamespace(content=None, tool_calls=[tool_call],
            model_dump=lambda exclude_none=True: {'role': 'assistant', 'content': None,
                'tool_calls': [{'id': 'timeline-1', 'type': 'function', 'function': {
                    'name': 'memory_timeline', 'arguments': '{"event_id": "cat"}'}}]})
        final = SimpleNamespace(content='It ended with the cat living with us.',
            tool_calls=[],
            model_dump=lambda exclude_none=True: {'role': 'assistant',
                                                  'content': 'It ended with the cat living with us.'})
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
        from unittest.mock import patch
        only_s2 = ([{'id': 's2', 'title': 'The misunderstanding', 'body': self.rows['s2']['content']}],
                   {'channel': 'fake', 'candidate_count': 1})
        with patch('veil.brain.memory_lookup.brain_retrieval_search', return_value=only_s2):
            chat.send('I thought she had abandoned the cat', message_id='read-through')
        self.assertGreaterEqual(len(model.call_args_list), 2)
        first_request = '\n'.join(
            message.get('content') if isinstance(message.get('content'), str) else ''
            for message in requests[0])
        self.assertIn('memory_timeline', first_request)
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


class RealChatRestartSequenceTests(ChatAssemblyFixture, unittest.TestCase):
    def test_topic_switch_history_trim_return_and_new_chat_memory(self):
        self.rows = {f'ev{i}': {'content': f'Video night {i}. We watched a brass lamp film. '
                                           'Then we talked for hours.',
                                'title': f'Video night {i}',
                                'created': f'2026-10-{10 + i:02d}T10:00:00'} for i in range(5)}
        self.seed_history(rounds=20)
        chat, model, memory = self.build(9000, cooldown=3)
        first = chat.send('video night brass lamp', message_id='seq-1')
        self.assertTrue(first)
        self.assertTrue(memory.last_context_refs)
        self.assertTrue(chat.trim_note, 'the long conversation must actually trim history')
        chat.send('今天吃什么', message_id='seq-2')
        # A new Chat/Memory over the same data (the real restart path).
        cfg = load_character(self.root, 'peter')
        cfg.provider['max_input_tokens'] = 9000
        cfg.memory['recall'] = {'cooldown_turns': 3, 'association_enabled': False}
        cfg.memory.update({'model': 'fake-embedding', 'input_cny_per_million': '0',
                           'mode': 'native', 'base_url': 'https://example.invalid/v1'})
        from veil.core.veil_agent import Budget
        from veil.brain.memory_agent import Memory
        from test_recall_rotation import seed_brain_rows
        store = Store(self.root / 'data')
        budget = Budget(store)
        model2 = Mock(return_value=(SimpleNamespace(content='Fictional reply', tool_calls=[]), 100, 20, 0))
        chat2 = Chat(cfg, store, budget, model2, output=[].append)
        seed_brain_rows(store.root / 'peter' / 'brain.db', self.rows)
        memory2 = Memory(cfg, store, budget, model2)
        memory2.embedder = lambda: None
        chat2.memory = memory2
        chat2.opening_pending = False
        chat2.send('还记得 video night 那次吗', message_id='seq-3')
        self.assertTrue(memory2.last_context_refs)
        self.assertIsNotNone(memory2.last_memory_budget)
