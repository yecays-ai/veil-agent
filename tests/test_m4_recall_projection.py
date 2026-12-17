"""M4 acceptance through the same Chat and native memory tools Peter uses."""
import json
import re
from types import SimpleNamespace
from unittest.mock import Mock

from test_recall_budget_419 import ChatAssemblyBudgetTests
from veil.brain.event_memory import EventMemory
from veil.brain.experience_memory import ExperienceMemory, load_settings
from veil.brain.memory_native import NativeMemoryTools


QUOTE = 'For the observatory, please tell me what changed, not another promise.'
START = 'At the observatory I thought I needed to make another promise.'
MIDDLE = 'I found our paper star tucked behind the map at the observatory.'
UNDERSTANDING = 'Later I understood she wanted me to act before she had to ask.'
RESULT = 'I put the postcard by the observatory window before sunrise.'
STORY = '\n\n'.join([START, QUOTE, MIDDLE, 'Details of each old argument. ' * 140, UNDERSTANDING, RESULT])


class RecallProjectionTests(ChatAssemblyBudgetTests):
    def setup_story(self, limit=32768, *, native_tools=True, stale=False, story=STORY, history=True):
        self.rows = {
            'observatory': {'content': story if not stale else story + '\n\nNew user correction in the saved note.',
                            'title': 'The observatory'},
            'other': {'content': 'An unrelated handmade ceramic figure.', 'title': 'Ceramic figure'},
        }
        if history:
            self.seed_history()
            self.store.append('peter/chat.jsonl', {'role': 'user', 'content': QUOTE, 'message_id': 'quote'})
            self.store.append('peter/chat.jsonl', {'role': 'assistant', 'content': 'Which part?',
                                                  'message_id': 'reply-to-quote'})
        chat, model, memory = self.build(limit)
        self.addCleanup(memory.__exit__, None, None, None)
        memory.judge.close()
        memory.judge = None
        chat.opening_pending = False
        memory.cfg.memory['events'] = {'enabled': True}
        if native_tools:
            native = NativeMemoryTools(memory)
            chat.tools = SimpleNamespace(tools=native.tools, invoke=Mock(wraps=native.invoke),
                                         description='Native memory tools.', capability_event=None,
                                         capability_event_model=None, capability_record=None,
                                         consume_capability_event=Mock())
        projection = EventMemory(memory)._projection(self.rows['observatory']['content'])
        memory.brain_authority.commit_event_bundle(
            projection=projection,
            event={'event_id': 'star-night', 'memory_id': 'observatory', 'title': 'The observatory',
                   'story': story, 'status': 'open', 'first_at': '2026-10-03T00:00:00',
                   'last_at': '2026-10-04T00:00:00'},
            stage={'event_id': 'star-night', 'stage_id': 'star-stage', 'at': '2026-10-03T00:00:00',
                   'text': MIDDLE, 'state': 'committed'})
        self.assertEqual(projection, memory.content_for('observatory', refresh=True))
        return chat, model, memory

    @staticmethod
    def contents(messages):
        return '\n'.join(m['content'] for m in messages if isinstance(m.get('content'), str))

    def add_recent_notes(self, chat, model, memory):
        chat.experience = ExperienceMemory(chat.cfg, self.store, memory.budget, model, chat.path,
                                           memory, load_settings({'enabled': True, 'recent_chars': 8000}))
        for key, row in self.rows.items():
            self.store.append(chat.experience.path, {'kind': 'entry', 'memory_id': key, 'title': row['title'],
                                                       'time': memory.budget.clock()})

    def test_daily_and_autonomous_requests_see_the_ending_without_transcript_or_duplicate_note(self):
        chat, model, memory = self.setup_story()
        self.add_recent_notes(chat, model, memory)
        for autonomy, limit in ((False, 32768), (True, 11000)):
            with self.subTest(autonomy=autonomy):
                chat.cfg.provider['max_input_tokens'] = limit
                model.reset_mock()
                if autonomy:
                    chat.send('wake context', autonomy=True, memory_query='observatory')
                else:
                    chat.send('observatory', message_id='ask')
                args, kwargs = model.call_args_list[0]
                sent = self.contents(args[0])
                for passage in (START, UNDERSTANDING, RESULT):
                    self.assertEqual(1, sent.count(passage), passage)
                self.assertNotIn(MIDDLE, sent)
                self.assertIn('memory_read with memory_id "observatory"', sent)
                self.assertIn('memory_timeline with event_id "star-night"', sent)
                self.assertEqual(1, sent.count(QUOTE))
                self.assertIn('An unrelated handmade ceramic figure.', sent)
                self.assertIn('memory_read', {tool['function']['name'] for tool in kwargs['tools']})
                item, = [row for row in memory.last_recall_debug['items'] if row['id'] == 'observatory']
                self.assertFalse(item['complete'])

    def test_deliberate_read_uses_the_id_from_the_actual_timeline_pointer(self):
        chat, model, memory = self.setup_story()
        def respond(messages, **kwargs):
            if len(model.call_args_list) == 1:
                sent = self.contents(messages)
                event_id = re.search(r'memory_timeline with event_id "([^"]+)"', sent).group(1)
                self.assertNotIn(MIDDLE, sent)
                arguments = json.dumps({'event_id': event_id})
                function = SimpleNamespace(name='memory_timeline', arguments=arguments)
                call = SimpleNamespace(id='read-event', function=function)
                wire = {'role': 'assistant', 'tool_calls': [{'id': call.id, 'type': 'function',
                         'function': {'name': function.name, 'arguments': arguments}}]}
                return SimpleNamespace(content=None, tool_calls=[call], model_dump=lambda **_: wire), 100, 20, 0
            tool_response = self.contents([row for row in messages if row['role'] == 'tool'])
            self.assertIn(MIDDLE, tool_response)
            self.assertIn(UNDERSTANDING, tool_response)
            return SimpleNamespace(content='I found the paper star.', tool_calls=[],
                                   model_dump=lambda **_: {'role': 'assistant', 'content': 'I found the paper star.'}), 110, 10, 0
        model.side_effect = respond
        chat.send('Tell me the full observatory story', message_id='read')
        self.assertEqual(2, model.call_count)
        self.assertEqual(' '.join(STORY.split()), memory.content_for('observatory', refresh=True))

    def test_missing_read_tool_does_not_intentionally_shorten_a_fitting_story(self):
        chat, model, memory = self.setup_story(native_tools=False)
        memory.recall_settings['excerpt_chars'] = 240
        chat.send('observatory', message_id='read')
        sent = self.contents(model.call_args_list[0].args[0])
        self.assertIn(STORY, sent)
        self.assertNotIn('memory_read with', sent)
        self.assertNotIn('memory_timeline with', sent)

    def test_short_story_and_flattened_projection_are_one_memory(self):
        story = '\n\n'.join((START, UNDERSTANDING, RESULT))
        chat, model, memory = self.setup_story(story=story)
        self.add_recent_notes(chat, model, memory)
        chat.send('observatory', message_id='projected')
        sent = self.contents(model.call_args_list[0].args[0])
        self.assertIn(story, sent)
        self.assertEqual(1, sent.count(UNDERSTANDING))

    def test_a_newer_note_is_not_deduped_against_an_older_event_body(self):
        chat, model, memory = self.setup_story(stale=True)
        self.add_recent_notes(chat, model, memory)
        chat.send('observatory', message_id='ask')
        self.assertIn('New user correction in the saved note.', self.contents(model.call_args_list[0].args[0]))

    def test_long_final_paragraph_keeps_the_penultimate_sentence(self):
        story = START + '\n\n' + 'The roof was green. ' * 100 + UNDERSTANDING + ' ' + RESULT
        chat, model, _ = self.setup_story(story=story)
        chat.send('wake', autonomy=True, memory_query='observatory')
        sent = self.contents(model.call_args_list[0].args[0])
        self.assertIn(UNDERSTANDING, sent)
        self.assertIn(RESULT, sent)
        self.assertNotIn(story, sent)

    def test_legacy_cap_does_not_hide_a_more_informative_recent_preview(self):
        story = START + '\n\n' + 'The roof was green. ' * 100 + UNDERSTANDING + ' ' + 'I waited. ' * 25 + RESULT
        chat, model, memory = self.setup_story(story=story)
        memory.recall_settings['excerpt_chars'] = 240
        self.add_recent_notes(chat, model, memory)
        chat.send('observatory', message_id='limited')
        sent = self.contents(model.call_args_list[0].args[0])
        self.assertIn(UNDERSTANDING, sent)
        self.assertNotIn(story, sent)

    def test_history_trim_does_not_rewrite_the_initial_recall_card(self):
        from test_free_reply import _text_message, _tool_message
        chat, model, _memory = self.setup_story(30000, story='\n\n'.join((START, QUOTE, RESULT)))
        chat.cfg.tools['max_steps'] = 4
        cards, quote_counts = [], []

        def respond(messages, **kwargs):
            recalled = self.contents([row for row in messages
                                      if row['role'] == 'system' and START in row['content']])
            cards.append(recalled)
            quote_counts.append(self.contents(messages).count(QUOTE))
            if len(cards) == 1:
                self.assertIn(START, recalled)
                self.assertIn('memory_catalog', {tool['function']['name'] for tool in kwargs['tools']})
                self.assertGreaterEqual(quote_counts[0], 1)
                # Nearly full request: the actual tool result forces a history trim.
                return _tool_message(('catalog', 'memory_catalog', {})), 29700, 20, 0
            self.assertIn(recalled, ('', cards[0]))
            self.assertLessEqual(quote_counts[-1], quote_counts[0])
            return _text_message('Done.'), 100, 10, 0

        model.side_effect = respond
        chat.send('observatory', message_id='trim')
        self.assertEqual(2, len(cards))

    def test_text_only_step_keeps_the_recall_card_but_offers_no_tools(self):
        from test_free_reply import _text_message, _tool_message
        chat, model, memory = self.setup_story(stale=True)
        self.add_recent_notes(chat, model, memory)
        chat.cfg.tools['max_steps'] = 2
        cards = []

        def respond(messages, **kwargs):
            sent = self.contents(messages)
            self.assertIn('New user correction', sent)
            card = self.contents([row for row in messages
                                  if row['role'] == 'system' and '[bucket_id:observatory]' in row['content']])
            cards.append(card)
            if len(cards) == 1:
                self.assertIn('memory_read with', card)
                return _tool_message(('catalog', 'memory_catalog', {})), 100, 20, 0
            self.assertFalse(kwargs.get('tools'))
            self.assertEqual(cards[0], card)
            self.assertIn('No callable tools are currently offered to the model.', sent)
            return _text_message('Done.'), 100, 10, 0

        model.side_effect = respond
        chat.send('observatory', message_id='text-only')
        self.assertEqual(2, len(cards))

    def test_non_opening_pinned_memory_is_not_shortened(self):
        chat, model, memory = self.setup_story()
        memory.brain_authority.call('trace', {'bucket_id': 'observatory', 'pinned': True})
        self.assertFalse(chat.opening_pending)
        chat.send('observatory', message_id='pinned')
        sent = self.contents(model.call_args_list[0].args[0])
        self.assertIn(STORY, sent)
        self.assertTrue(next(item for item in memory.last_recall_debug['items'] if item['id'] == 'observatory')['complete'])

    def test_roomy_wake_keeps_auxiliary_context_with_a_preview(self):
        chat, model, memory = self.setup_story(history=False)
        chat.send('wake', autonomy=True, memory_query='observatory',
                  extra_context='A moth is on the porch. AUXILIARY_WAKE_FACT')
        sent = self.contents(model.call_args_list[0].args[0])
        self.assertIn(UNDERSTANDING, sent)
        self.assertNotIn(STORY, sent)
        self.assertIn('AUXILIARY_WAKE_FACT', sent)
        self.assertEqual('fits', memory.last_memory_budget['reason'])
