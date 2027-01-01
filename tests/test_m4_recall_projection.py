"""M4 acceptance through the same Chat and native memory tools Peter uses."""
import json
import re
import unittest
from contextlib import closing
from unittest.mock import Mock

from test_recall_budget_419 import ChatAssemblyFixture, message_text, native_chat_tools

from tests.chat_fixture import _text_message, _tool_message
from veil.brain.experience_memory import ExperienceMemory, load_settings
from veil.brain.storage import brain_events, brain_writer

QUOTE = 'For the observatory, please tell me what changed, not another promise.'
START = 'At the observatory I thought I needed to make another promise.'
MIDDLE = 'I found our paper star tucked behind the map at the observatory.'
UNDERSTANDING = 'Later I understood she wanted me to act before she had to ask.'
RESULT = 'I put the postcard by the observatory window before sunrise.'
STORY = '\n\n'.join([START, QUOTE, MIDDLE, 'Details of each old argument. ' * 140, UNDERSTANDING, RESULT])


class RecallProjectionTests(ChatAssemblyFixture, unittest.TestCase):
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
        chat.opening_pending = False
        memory.cfg.memory['events'] = {'enabled': True}
        if native_tools:
            _, chat.tools = native_chat_tools(memory)
        body = self.rows['observatory']['content']
        memory.brain_authority.commit_event_bundle(
            body=body,
            event={'event_id': 'star-night', 'memory_id': 'observatory', 'title': 'The observatory',
                   'status': 'open', 'first_at': '2026-10-03T00:00:00',
                   'last_at': '2026-10-04T00:00:00'},
            stage={'event_id': 'star-night', 'stage_id': 'star-stage', 'at': '2026-10-03T00:00:00',
                   'text': MIDDLE, 'state': 'committed'})
        self.assertEqual(body, memory.content_for('observatory'))
        return chat, model, memory

    def add_recent_notes(self, chat, model, memory):
        import sqlite3
        from contextlib import closing

        from veil.brain.storage import brain_writer
        stamp = memory.budget.clock()
        with closing(sqlite3.connect(memory.brain_authority.db_path)) as db, db:
            for key in self.rows:
                db.execute('UPDATE memories SET created=? WHERE id=?', (stamp, key))
            brain_writer.refresh_digest(db)
        chat.experience = ExperienceMemory(chat.cfg, self.store, memory.budget, memory, load_settings({'enabled': True, 'recent_chars': 8000}))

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
                sent = message_text(args[0])
                for passage in (START, UNDERSTANDING, RESULT):
                    self.assertEqual(1, sent.count(passage), passage)
                self.assertEqual(not autonomy, MIDDLE in sent)
                self.assertEqual(autonomy, '[bucket_id:observatory] The observatory (excerpt: read_memory)' in sent)
                self.assertIn('[event_id:star-night]', sent)
                self.assertEqual(1, sum(row['content'].count(QUOTE) for row in args[0] if row['role'] == 'user'))
                self.assertEqual(int(not autonomy), sum(row['content'].count(QUOTE) for row in args[0] if row['role'] == 'system'))
                self.assertIn('An unrelated handmade ceramic figure.', sent)
                self.assertIn('read_memory', {tool['function']['name'] for tool in kwargs['tools']})
                item, = [row for row in memory.last_recall_debug['items'] if row['id'] == 'observatory']
                self.assertEqual(not autonomy, item['complete'])

    def test_deliberate_read_uses_the_id_from_the_actual_timeline_pointer(self):
        chat, model, memory = self.setup_story()
        memory.recall_settings['excerpt_chars'] = 320
        chat.tool_groups = ('memory_admin',)
        chat.cfg.tools['max_steps'] = 3

        def respond(messages, **kwargs):
            offered = {t['function']['name']: t['function'] for t in kwargs.get('tools') or []}
            sent = message_text(messages)
            if model.call_count == 1:
                self.assertNotIn('memory_timeline', offered)
                self.assertNotIn('memory_timeline', sent)
                self.assertIn('memory_timeline', offered['read_memory']['description'])
                group = re.search(r'(\w+) \([^)]*memory_timeline', offered['expand_capability']['description'])[1]
                return _tool_message(('expand', 'expand_capability', {'groups': [group]})), 100, 20, 0
            if model.call_count == 2:
                self.assertIn('memory_timeline', offered)
                event_id = re.search(r'\[event_id:([^\]]+)\]', sent).group(1)
                self.assertNotIn(MIDDLE, sent)
                return _tool_message(('read-event', 'memory_timeline', {'event_id': event_id})), 100, 20, 0
            tool_response = message_text([row for row in messages if row['role'] == 'tool'])
            self.assertIn(MIDDLE, tool_response)
            self.assertIn(UNDERSTANDING, tool_response)
            return _text_message('I found the paper star.'), 110, 10, 0
        model.side_effect = respond
        chat.send('Tell me the full observatory story', message_id='read')
        self.assertEqual(3, model.call_count)
        self.assertEqual(STORY, memory.content_for('observatory'))

    def test_request_clipped_memory_page_resumes_and_only_authorizes_append(self):
        story = ('Along the "north" ridge.\n' * 200).strip()  # fits in the native tool's first page
        chat, model, memory = self.setup_story(10000, story=story, history=False)
        chat.cfg.tools['max_steps'] = 7
        chat.cfg.memory['recall']['enabled'] = False
        pages = []

        def respond(messages, **kwargs):
            last = messages[-1]['content']
            match messages[-1].get('tool_call_id'):
                case None:
                    call = ('shelf', 'mem_shelf', {})
                case 'shelf':
                    key = next(x['memory_id'] for x in json.loads(last)['items'] if x['title'] == 'The observatory')
                    call = ('first', 'read_memory', {'memory_id': key})
                case 'first':
                    page = json.loads(last)
                    pages.append(page)
                    self.assertIn('Along the "north" ridge.\n', page['text'])
                    self.assertLess(len(page['text']), len(story))
                    self.assertEqual(page['next_offset'], len(page['text']))
                    call = ('second', 'read_memory', {'memory_id': page['memory_id'], 'offset': page['next_offset'],
                                                      'version': page['version'], 'limit': 32})
                case 'second':
                    page = json.loads(last)
                    pages.append(page)
                    old = json.loads(next(m['content'] for m in messages if m.get('tool_call_id') == 'first'))
                    self.assertLess(len(old['text']), len(pages[0]['text']))
                    self.assertEqual(old['next_offset'], len(old['text']))
                    self.assertEqual((page['offset'], page['version']), (pages[0]['next_offset'], pages[0]['version']))
                    call = ('rewrite', 'trace_mem', {'bucket_id': page['memory_id'], 'content': 'Replace what I saw.'})
                case 'rewrite':
                    self.assertEqual(memory.surfaced_versions['observatory'].spans, ((0, pages[-1]['next_offset']),))
                    self.assertIn('partly read', last)
                    call = ('append', 'hold', {'link_to': pages[0]['memory_id'], 'content': 'Another walk.'})
                case 'append':
                    self.assertIn('appended new progress', last)
                    return _text_message('Done.'), 100, 10, 0
            return _tool_message(call), {2: 8800, 3: 9950}.get(model.call_count, 6200), 20, 0

        model.side_effect = respond
        chat.send('Check the shelf.', message_id='read-page')
        self.assertEqual(model.call_count, 6)

    def test_clipped_history_pages_resume_without_edit_permission(self):
        story = ('Along the "north" ridge.\n' * 200).strip()
        chat, model, memory = self.setup_story(10000, story=story, history=False)
        chat.cfg.tools['max_steps'] = 7
        chat.cfg.memory['recall']['enabled'] = False
        native, chat.tools = native_chat_tools(memory)
        self.assertEqual(native.invoke('read_memory', {'memory_id': 'observatory'})[1], '成功')
        update = native.invoke('trace_mem', {'bucket_id': 'observatory', 'content': 'Current understanding.'})
        self.assertEqual(update[1], '成功', update)
        full = json.loads(native.invoke('memory_history', {'memory_id': 'observatory'})[0])
        self.assertIsNone(full['next_offset'])
        memory.surfaced_versions.clear()
        memory.search_candidates = Mock(return_value=[])  # isolate direct reading from automatic recall
        chat.experience = None
        pages = []

        def respond(messages, **kwargs):
            last = messages[-1]['content']
            match messages[-1].get('tool_call_id'):
                case None:
                    call = ('shelf', 'mem_shelf', {})
                case 'shelf':
                    key = next(x['memory_id'] for x in json.loads(last)['items'] if x['title'] == 'The observatory')
                    call = ('first', 'memory_history', {'memory_id': key})
                case 'first':
                    page = json.loads(last)
                    pages.append(page)
                    self.assertIn('Along the "north" ridge.\n', page['text'])
                    self.assertLess(page['next_offset'], len(full['text']))
                    self.assertEqual(page['next_offset'], len(page['text']))
                    call = ('second', 'memory_history', {'memory_id': page['memory_id'], 'offset': page['next_offset'],
                                                        'version': page['version'], 'limit': 32})
                case 'second':
                    page = json.loads(last)
                    pages.append(page)
                    old = json.loads(next(m['content'] for m in messages if m.get('tool_call_id') == 'first'))
                    self.assertLess(len(old['text']), len(pages[0]['text']))
                    self.assertEqual(old['next_offset'], len(old['text']))
                    self.assertEqual((page['offset'], page['version']), (pages[0]['next_offset'], pages[0]['version']))
                    self.assertEqual(''.join(p['text'] for p in pages), full['text'][:page['next_offset']])
                    call = ('rewrite', 'trace_mem', {'bucket_id': page['memory_id'], 'content': 'Do not write this.'})
                case 'rewrite':
                    self.assertNotIn('observatory', memory.surfaced_versions)
                    self.assertIn('Read it again', last)
                    return _text_message('Done.'), 100, 10, 0
            return _tool_message(call), {2: 8800, 3: 9950}.get(model.call_count, 6200), 20, 0

        model.side_effect = respond
        chat.send('Check the shelf history.', message_id='read-history-page')
        self.assertEqual(model.call_count, 5)
        self.assertEqual(memory.content_for('observatory'), 'Current understanding.')

    def test_clipped_timeline_keeps_memory_id_and_resumes_at_first_unsent_stage(self):
        story = 'An intact current body.'
        chat, model, memory = self.setup_story(14000, story=story, history=False)
        chat.cfg.tools['max_steps'] = 5
        memory.search_candidates = Mock(return_value=[])
        chat.experience = None
        stage_text = '时间天气事情细节。' * 220
        db_path = memory.brain_authority.db_path
        with closing(brain_writer.connect_write(db_path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for i in range(5):
                brain_events.upsert_stage(db, {'stage_id': f'long-{i}', 'event_id': 'star-night', 'text': stage_text,
                    'state': 'committed', 'at': '2026-10-12T10:00:00'}, i)
            brain_writer.apply_digest(db)

        def respond(messages, **kwargs):
            last = messages[-1]['content']
            match messages[-1].get('tool_call_id'):
                case None:
                    call = ('timeline', 'memory_timeline', {'event_id': 'star-night', 'limit': 5})
                case 'timeline':
                    self.assertIn(story, last)
                    self.assertIn('memory:observatory', last)
                    offset = int(re.search(r'next_offset: (\d+)$', last).group(1))
                    self.assertLess(offset, 5)
                    self.assertGreater(offset, 1)
                    self.assertEqual(last.count(stage_text), offset - 1)
                    call = ('resume', 'memory_timeline', {'event_id': 'star-night', 'offset': offset, 'limit': 1})
                case 'resume':
                    self.assertNotIn(story, last)
                    self.assertIn(stage_text, last)
                    first = next(m['content'] for m in messages if m.get('tool_call_id') == 'timeline')
                    mid = re.search(r'^memory:(.+)$', first, flags=re.M).group(1)
                    call = ('more', 'hold', {'link_to': mid, 'content': 'The next chapter.'})
                case 'more':
                    self.assertIn('appended new progress', last)
                    return _text_message('Done.'), 100, 10, 0
            return _tool_message(call), 100, 20, 0

        model.side_effect = respond
        chat.send('Please inspect the timeline.', message_id='read-timeline')
        self.assertEqual(model.call_count, 4)
        self.assertIn('The next chapter.', memory.content_for('observatory'))

    def test_clipped_timeline_body_cannot_authorize_full_rewrite(self):
        story = 'First chapter. ' * 1000 + 'UNREAD ENDING.'
        chat, model, memory = self.setup_story(10000, story=story, history=False)
        chat.cfg.tools['max_steps'] = 5
        memory.search_candidates = Mock(return_value=[])
        chat.experience = None

        def respond(messages, **kwargs):
            last = messages[-1]['content']
            match messages[-1].get('tool_call_id'):
                case None:
                    call = ('timeline', 'memory_timeline', {'event_id': 'star-night'})
                case 'timeline':
                    self.assertIn('First chapter.', last)
                    self.assertNotIn('UNREAD ENDING.', last)
                    self.assertIn('memory:observatory', last)
                    self.assertEqual(re.search(r'next_offset: (\d+)$', last).group(1), '0')
                    mid = re.search(r'^memory:(.+)$', last, flags=re.M).group(1)
                    call = ('rewrite', 'trace_mem', {'bucket_id': mid, 'content': 'Incomplete replacement.'})
                case 'rewrite':
                    self.assertIn('partly read', last)
                    self.assertEqual(memory.surfaced_versions['observatory'], '')
                    call = ('more', 'hold', {'link_to': 'observatory', 'content': 'Continuation.'})
                case 'more':
                    self.assertIn('appended new progress', last)
                    return _text_message('Done.'), 100, 10, 0
            return _tool_message(call), 100, 20, 0

        model.side_effect = respond
        chat.send('Please inspect the timeline.', message_id='read-incomplete-timeline')
        self.assertEqual(model.call_count, 4)
        self.assertIn('UNREAD ENDING.', memory.content_for('observatory'))

    def test_short_story_and_flattened_projection_are_one_memory(self):
        story = '\n\n'.join((START, UNDERSTANDING, RESULT))
        chat, model, memory = self.setup_story(story=story)
        self.add_recent_notes(chat, model, memory)
        chat.send('observatory', message_id='projected')
        sent = message_text(model.call_args_list[0].args[0])
        self.assertIn(story, sent)
        self.assertEqual(1, sent.count(UNDERSTANDING))

    def test_legacy_cap_does_not_hide_a_more_informative_recent_preview(self):
        story = START + '\n\n' + 'The roof was green. ' * 100 + UNDERSTANDING + ' ' + 'I waited. ' * 25 + RESULT
        chat, model, memory = self.setup_story(story=story)
        memory.recall_settings['excerpt_chars'] = 240
        self.add_recent_notes(chat, model, memory)
        chat.send('observatory', message_id='limited')
        sent = message_text(model.call_args_list[0].args[0])
        self.assertIn(UNDERSTANDING, sent)
        self.assertNotIn(story, sent)

    def test_history_trim_does_not_rewrite_the_initial_recall_card(self):
        chat, model, _memory = self.setup_story(30000, story='\n\n'.join((START, QUOTE, RESULT)))
        chat.cfg.tools['max_steps'] = 4
        cards, quote_counts = [], []

        def respond(messages, **kwargs):
            recalled = message_text([row for row in messages
                                      if row['role'] == 'system' and START in row['content']])
            cards.append(recalled)
            quote_counts.append(message_text(messages).count(QUOTE))
            if len(cards) == 1:
                self.assertIn(START, recalled)
                self.assertIn('mem_shelf', {tool['function']['name'] for tool in kwargs['tools']})
                self.assertGreaterEqual(quote_counts[0], 1)
                # Nearly full request: the actual tool result forces a history trim.
                return _tool_message(('catalog', 'mem_shelf', {})), 29700, 20, 0
            self.assertIn(recalled, ('', cards[0]))
            self.assertLessEqual(quote_counts[-1], quote_counts[0])
            return _text_message('Done.'), 100, 10, 0

        model.side_effect = respond
        chat.send('observatory', message_id='trim')
        self.assertEqual(2, len(cards))

    def test_text_only_step_keeps_the_recall_card_but_offers_no_tools(self):
        chat, model, memory = self.setup_story(stale=True)
        self.add_recent_notes(chat, model, memory)
        chat.cfg.tools['max_steps'] = 2
        cards = []

        def respond(messages, **kwargs):
            sent = message_text(messages)
            self.assertIn('New user correction in the saved note.', sent)
            card = message_text([row for row in messages
                                  if row['role'] == 'system' and '[bucket_id:observatory]' in row['content']])
            cards.append(card)
            if len(cards) == 1:
                self.assertIn('[event_id:star-night]', card)
                self.assertNotIn('Stages and sources', card)
                return _tool_message(('catalog', 'mem_shelf', {})), 100, 20, 0
            self.assertFalse(kwargs.get('tools'))
            self.assertEqual(cards[0], card)
            self.assertIn('Tool steps are finished.', sent)
            return _text_message('Done.'), 100, 10, 0

        model.side_effect = respond
        chat.send('observatory', message_id='text-only')
        self.assertEqual(2, len(cards))

    def test_non_opening_pinned_memory_is_not_shortened(self):
        chat, model, memory = self.setup_story()
        memory.brain_authority.call('trace_mem', {'bucket_id': 'observatory', 'pinned': True})
        self.assertFalse(chat.opening_pending)
        chat.send('observatory', message_id='pinned')
        sent = message_text(model.call_args_list[0].args[0])
        self.assertIn(STORY, sent)
        self.assertTrue(next(item for item in memory.last_recall_debug['items'] if item['id'] == 'observatory')['complete'])

    def test_roomy_wake_keeps_full_story_and_auxiliary_context(self):
        chat, model, memory = self.setup_story(history=False)
        chat.send('wake', autonomy=True, memory_query='observatory',
                  extra_context='A moth is on the porch. AUXILIARY_WAKE_FACT')
        sent = message_text(model.call_args_list[0].args[0])
        self.assertIn(UNDERSTANDING, sent)
        self.assertIn(STORY, sent)
        self.assertIn('AUXILIARY_WAKE_FACT', sent)
        self.assertEqual('fits', memory.last_memory_budget['reason'])
