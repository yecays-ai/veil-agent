"""Fictional chat, tool-loop and restart checks for Stage 1 memory formation."""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import test_phase4_m3_dream as dream
from test_memory_363 import memory_character

from veil.brain.consolidation_state import load_experience_settings
from veil.brain.experience_memory import ExperienceMemory
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.brain.memory_tool_protocol import turn_provenance
from veil.brain.storage import brain_events, brain_read, brain_writer
from veil.brain.storage.brain_lock import write_lock
from veil.chat.message_actions import delete_messages, edit_message
from veil.core.veil_agent import Budget, Store


def _make_cfg(root: Path):
    cfg = memory_character()
    cfg.memory['events'] = {'enabled': True, 'timeline_page': 20, 'evidence_minutes': 30}
    cfg.memory['experience'] = {'enabled': True, 'day_end': '23:30', 'recent_days': 3, 'recent_chars': 1500}
    return cfg


def _msg_row(mid: str, role: str, content: str, when: datetime) -> dict:
    return {'message_id': mid, 'role': role, 'content': content, 'time': when.isoformat(timespec='seconds')}


class FormationFlowTests(unittest.TestCase):
    def env(self, model):
        _, self.store, _, self.memory, self.native, self.chat = dream.ToolFirstDreamTests._build_env(
            self, model, max_input_tokens=64000)
        self.output = []
        self.chat.output = self.output.append
        self.cons = self.chat.consolidation

    def test_recall_uses_the_current_reason_and_never_treats_it_as_body(self):
        self.env(None)
        reason = 'It was our first reunion.'
        self.native.invoke('hold', {'content': 'I saw the Moon.', 'title': 'Moon', 'why_remembered': reason})
        page = json.loads(self.native.invoke('mem_shelf', {})[0])
        mid = page['items'][0]['memory_id']
        self.assertIn(reason, self.native.invoke('recall', {'query': 'reunion'})[0])
        self.assertIn(reason, str(self.memory.context('reunion', include_opening=False)))

        def change(value):
            return self.native.invoke('trace_mem', {'bucket_id': mid, 'why_remembered': value})

        self.assertEqual(change('A promise.')[1], '成功')
        self.assertNotIn(mid, self.native.invoke('recall', {'query': 'reunion'})[0])
        self.assertIn(mid, self.native.invoke('recall', {'query': 'promise'})[0])
        self.assertEqual(change('')[1], '成功')
        card = json.loads(self.native.invoke('read_memory', {'memory_id': mid})[0])
        self.assertNotIn('why_remembered:', card['text'])
        self.assertTrue(card['text'].endswith('I saw the Moon.'))
        reopened = Memory(self.memory.cfg, self.store, self.memory.budget)
        self.addCleanup(reopened.__exit__, None, None, None)
        reopened.embedder = lambda: None
        tools = NativeMemoryTools(reopened)
        for word in ('promise', 'reunion'):
            self.assertNotIn(mid, tools.invoke('recall', {'query': word})[0])
        self.assertTrue(tools.panel_edit(mid, {'why_remembered': 'A new perspective.'})[0])
        self.assertIn(mid, tools.invoke('recall', {'query': 'perspective'})[0])
        self.assertTrue(tools.panel_edit(mid, {'why_remembered': ''})[0])
        self.assertNotIn('why_remembered:', json.loads(tools.invoke('read_memory', {'memory_id': mid})[0])['text'])

    def test_memory_tools_have_distinct_jobs_and_merge_needs_both_complete_versions(self):
        self.env(None)
        call = self.native.invoke
        schemas = {t.name: t.inputSchema['properties'] for t in self.native.tools}
        self.assertTrue({'title', 'content', 'link_to'} <= schemas['hold'].keys())
        self.assertFalse({'target_id', 'merge_ids', 'merge_into'} & schemas['hold'].keys())
        self.assertTrue({'bucket_id', 'content', 'merge_ids'} <= schemas['trace_mem'].keys())
        self.assertNotIn('merge_into', schemas['trace_mem'])
        a, b = [call('hold', {'title': v, 'content': v + ' long paragraph.' * 20})[0].memory_receipt[0]
                for v in ('Moon', 'River')]
        before = self.memory.content_for(a), self.memory.content_for(b)
        self.memory.surfaced_versions.clear()
        call('read_memory', {'memory_id': a, 'limit': 15})
        call('read_memory', {'memory_id': b})
        merge = {'bucket_id': a, 'merge_ids': [b], 'content': 'Both memories combined.'}
        self.assertEqual(call('trace_mem', merge)[1], '被拒绝')
        self.assertEqual((self.memory.content_for(a), self.memory.content_for(b)), before)
        self.assertFalse(self.memory.is_archived(b))
        call('read_memory', {'memory_id': a})
        self.assertEqual(call('hold', {'target_id': a, 'content': 'Old path'})[1], '被拒绝')
        self.assertEqual(call('trace_mem', {'bucket_id': b, 'merge_into': a})[1], '被拒绝')
        self.assertEqual(call('trace_mem', {'bucket_id': a, 'merge_ids': [b]})[1], '被拒绝')
        stage_ids = {stage['stage_id'] for mid in (a, b) for stage in self.native.events.detail(
            self.native.events.event_for_memory(mid))['stages']}
        self.assertEqual(call('trace_mem', merge)[1], '成功')
        self.assertEqual(self.memory.content_for(a), merge['content'])
        self.assertTrue(self.memory.is_archived(b))
        self.assertEqual({stage['stage_id'] for stage in self.native.events.detail(
            self.native.events.event_for_memory(a))['stages']}, stage_ids)

    def test_merge_event_into_standalone_preserves_its_stages_and_sources(self):
        from test_memory import seed_brain_memory

        self.env(None)
        call = self.native.invoke
        seed_brain_memory(self.memory, 'standalone', 'A note before the event.', title='Notebook')
        self.store.append(self.chat.path, _msg_row('arrival', 'user', 'The parcel arrived.', datetime.now().astimezone()))
        source = call('hold', {'title': 'Parcel', 'content': 'The parcel arrived.',
                              'sources': ['chat:arrival']})[0].memory_receipt[0]
        original_event = self.native.events.event_for_memory(source)
        original_stage = self.native.events.stages(original_event)[0]['stage_id']
        for mid in ('standalone', source):
            self.assertEqual(call('read_memory', {'memory_id': mid})[1], '成功')
        result, status, _ = call('trace_mem', {'bucket_id': 'standalone', 'merge_ids': [source],
                                             'content': 'A note before the event. The parcel arrived.'})
        self.assertEqual(status, '成功', result)
        event_id = self.native.events.event_for_memory('standalone')
        self.assertIn(original_stage, {s['stage_id'] for s in self.native.events.stages(event_id)})
        self.assertEqual(len(self.native.events.stages(event_id)), 2)
        self.assertIn('[chat:arrival]', call('read_memory', {'memory_id': 'standalone'})[0])
        self.assertTrue(self.memory.is_archived(source))
        self.assertTrue(any(v['body'] == 'A note before the event.' for v in self.native.panel_versions('standalone')))

    def test_merge_archive_and_restore_keep_each_source_reason(self):
        self.env(None)
        call = self.native.invoke
        target = call('hold', {'title': 'Moon', 'content': 'I saw the Moon.', 'why_remembered': 'Moon reason.'})[0].memory_receipt[0]
        sources = []
        for title in ('River', 'Lake', 'Sea'):
            mid = call('hold', {'title': title, 'content': 'A little water.'})[0].memory_receipt[0]
            self.assertEqual(call('hold', {'link_to': mid, 'content': 'I saw a boat.',
                                          'why_remembered': 'Boat reason.'})[1], '成功')
            self.assertIn('Boat reason.', call('read_memory', {'memory_id': mid})[0])
            sources.append(mid)
        fallback, cleared, explicit = sources
        self.assertEqual(self.memory._brain_read(lambda r: r.memory(fallback))['why_remembered'], '')
        self.assertEqual(call('trace_mem', {'bucket_id': cleared, 'why_remembered': ''})[1], '成功')
        self.assertEqual(call('trace_mem', {'bucket_id': explicit, 'why_remembered': 'Sea reason.'})[1], '成功')
        bodies = {mid: self.memory.content_for(mid) for mid in sources}
        histories = {mid: {v['old_content'] for v in self.memory._brain_read(lambda r: r.versions(mid))}
                     for mid in sources}
        stages = {s['stage_id'] for mid in (target, *sources)
                  for s in self.native.events.stages(self.native.events.event_for_memory(mid))}
        for mid in (target, *sources):
            self.assertEqual(call('read_memory', {'memory_id': mid})[1], '成功')
        result, status, _ = call('trace_mem', {'bucket_id': target, 'merge_ids': sources, 'content': 'A combined memory.'})
        self.assertEqual(status, '成功', result)
        self.assertEqual({s['stage_id'] for s in self.native.events.stages(
            self.native.events.event_for_memory(target))}, stages)
        for mid, reason in ((fallback, 'Boat reason.'), (cleared, ''), (explicit, 'Sea reason.')):
            self.assertTrue(self.memory.is_archived(mid))
            card = self.memory._brain_read(lambda r: r.memory(mid))
            self.assertEqual(card['why_remembered'] or '', reason)
            self.assertEqual(card['body'], bodies[mid])
            versions = {v['old_content'] for v in self.memory._brain_read(lambda r: r.versions(mid))}
            self.assertTrue(histories[mid] <= versions)
            self.assertTrue(self.native.panel_unarchive(mid)[0])
            text = call('read_memory', {'memory_id': mid})[0]
            if reason:
                self.assertIn(reason, text)
            else:
                self.assertNotIn('Boat reason.', text)
            self.assertNotIn('Moon reason.', text)

    def test_merge_protects_user_edited_source_even_when_both_are_fully_read(self):
        self.env(None)
        call = self.native.invoke
        a, b = [call('hold', {'title': name, 'content': 'I saw the ' + name})[0].memory_receipt[0]
                for name in ('Moon', 'River')]
        self.assertTrue(self.native.panel_edit(a, {'content': 'My handwritten recollection'})[0])
        for key in (a, b):
            call('read_memory', {'memory_id': key})
        self.assertEqual(call('trace_mem', {'bucket_id': b, 'merge_ids': [a], 'content': 'Both details'})[1], '被拒绝')
        self.assertIn('My handwritten recollection', call('read_memory', {'memory_id': a})[0])
        self.assertEqual(self.memory.content_for(b), 'I saw the River')
        self.assertEqual(json.loads(call('mem_shelf', {})[0])['total'], 2)

    def test_restore_reason_after_clear_preserves_empty_and_nonempty_history(self):
        self.env(None)
        call = self.native.invoke
        mid = call('hold', {'title': 'Moon', 'content': 'I saw the Moon.', 'why_remembered': 'First reunion.'})[0].memory_receipt[0]
        self.assertTrue(self.native.panel_edit(mid, {'why_remembered': ''})[0])
        old = self.native.panel_versions(mid)[0]
        self.assertEqual(old['why_remembered'], 'First reunion.')
        self.assertTrue(self.native.panel_restore_version(mid, old['index'])[0])
        self.assertIn('First reunion.', call('read_memory', {'memory_id': mid})[0])
        self.assertIn(mid, call('recall', {'query': 'reunion'})[0])
        empty = self.native.panel_versions(mid)[0]
        self.assertEqual(empty['why_remembered'], '')
        self.assertTrue(self.native.panel_restore_version(mid, empty['index'])[0])
        self.assertNotIn(mid, call('recall', {'query': 'reunion'})[0])
        self.assertNotIn('why_remembered:', call('read_memory', {'memory_id': mid})[0])

    def test_chat_appends_to_the_visible_order_before_dream(self):
        calls = []

        def model(messages, tools=None, **kwargs):
            calls.append(messages[-1]['role'])
            if messages[-1]['role'] == 'user':
                self.assertIn('hold', [t['function']['name'] for t in tools])
                text = '\n'.join(m.get('content') or '' for m in messages if isinstance(m.get('content'), str))
                visible = re.search(r'\[(?:memory_id|bucket_id):([\w-]+)\][^\[]*?picked stickers', text)
                self.assertIsNotNone(visible)
                return dream._tool_msg([('save', 'hold', {'link_to': visible[1], 'content': 'Stickers arrived!'})]), 100, 12, 0, 'tool_calls'
            self.assertIn('appended new progress', messages[-1]['content'])
            return dream._text_msg('Finally!'), 100, 10, 0, 'stop'

        self.env(model)
        self.native.invoke('hold', {'title': 'Stickers', 'content': 'I picked stickers to order last week.'})
        self.memory.surfaced_versions.clear()
        self.chat.send('The stickers arrived!', message_id='delivery')
        self.assertEqual(calls, ['user', 'tool'])
        self.assertTrue(any('hold' in str(row) for row in self.output), self.output)
        result = self.native.invoke('recall', {'query': 'stickers'})[0]
        self.assertIn('picked stickers', result)
        self.assertIn('Stickers arrived!', result)
        eid = re.search(r'event_id: ([\w-]+)', result)[1]
        self.assertIn('[chat:delivery]', self.native.invoke('memory_timeline', {'event_id': eid})[0])

    def test_distinct_orders_and_sources_do_not_collapse_on_same_day(self):
        self.env(None)
        for mid in ('u1', 'u2'):
            self.store.append(self.chat.path, _msg_row(mid, 'user', 'Arrived!', datetime.now().astimezone()))
        for title in ('order A', 'order B'):
            r = self.native.invoke('hold', {'title': title, 'content': title})[0]
            key = re.search(r'memory ([\w-]+)', r)[1]
            for ref in ('u1', 'u1', 'u2'):
                reply, status, _ = self.native.invoke('hold', {'link_to': key, 'content': 'Arrived!', 'sources': ['chat:' + ref]})
                self.assertEqual(status, '成功', reply)
                self.assertIn(key, reply)
            self.assertEqual(self.memory.content_for(key).count('Arrived!'), 2)

    def test_reassignment_checks_owner_and_preserves_corrected_body(self):
        self.env(None)
        def save(**kwargs):
            text, status, _ = self.native.invoke('hold', kwargs)
            self.assertEqual(status, '成功', text)
            return re.search(r'[Mm]emory ([\w-]+)', text)[1]

        a, b, c = [save(title=n, content=n + ' blue') for n in 'ABC']
        save(link_to=a, content='Errand')
        read = json.loads(self.native.invoke('read_memory', {'memory_id': a})[0])
        timeline = self.native.invoke('memory_timeline', {'event_id': read['event_id']})[0]
        stage = re.search(r'\[(s-[\w-]+)\][^\n]*Errand', timeline)[1]
        wrong = {'bucket_id': c, 'move_stage': stage, 'move_to': b}
        self.assertEqual(self.native.invoke('trace_mem', wrong)[1], '被拒绝')
        self.assertNotIn('Errand', self.memory.content_for(b))
        self.assertEqual(self.native.invoke('read_memory', {'memory_id': a})[1], '成功')
        self.assertEqual(self.native.invoke('trace_mem', {'bucket_id': a, 'content': 'Corrected to red, including a separate errand.'})[1], '成功')
        split = {'bucket_id': a, 'split_stages': [stage]}
        self.assertEqual(self.native.invoke('trace_mem', split)[1], '被拒绝')
        self.assertIn('Corrected to red', self.memory.content_for(a))
        self.assertEqual(self.native.invoke('read_memory', {'memory_id': a})[1], '成功')
        self.assertEqual(self.native.invoke('trace_mem', {'bucket_id': a, 'content': 'Corrected to red\n\nErrand'})[1], '成功')
        self.assertEqual(self.native.invoke('trace_mem', split)[1], '成功')
        self.assertEqual(self.memory.content_for(a), 'Corrected to red')

    def test_dream_browses_only_still_current_pending_chat(self):
        def model(messages, **kwargs):
            if messages[-1]['role'] == 'user':
                edit_message(self.chat, 'A', 'corrected delivery')
                delete_messages(self.chat, ['B'])
                return dream._tool_msg([('browse', 'dig_back', {'pending_only': True})]), 100, 10, 0, 'tool_calls'
            self.assertIn('Delivery C', messages[-1]['content'])
            self.assertNotIn('Delivery A', messages[-1]['content'])
            self.assertNotIn('Delivery B', messages[-1]['content'])
            return dream._text_msg('Done.'), 100, 10, 0, 'stop'

        self.env(model)
        for mid in 'ABC':
            self.store.append(self.chat.path, _msg_row(mid, 'user', 'Delivery ' + mid, datetime.now().astimezone()))
        result = self.cons.run_once()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['inputs']['chat_ids'], ['C'])
        self.assertEqual(self.cons.status()['effective']['pending_chat'], 1)

    def test_dream_original_is_withdrawn_on_edit_or_delete(self):
        def model(messages, **kwargs):
            result = messages[-1]['content']
            if messages[-1]['role'] == 'user':
                return dream._tool_msg([('browse', 'dig_back', {'pending_only': True})]), 100, 10, 0, 'tool_calls'
            if 'Unreviewed chat' in result:
                refs = re.findall(r'\[(chat:[\w-]+)\] (Delivery \w+)', result)
                return dream._tool_msg([(title, 'hold', {'title': title, 'content': title, 'sources': [ref]})
                                        for ref, title in refs]), 100, 10, 0, 'tool_calls'
            return dream._text_msg('Done.'), 100, 10, 0, 'stop'

        self.env(model)
        for n in 'AB':
            self.store.append(self.chat.path, _msg_row(n, 'user', 'Delivery ' + n, datetime.now().astimezone()))
        result = self.cons.run_once()
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(self.native.events.visible_events()), 2)
        edit_message(self.chat, 'A', 'In transit')
        delete_messages(self.chat, ['B'])
        self.assertFalse(self.native.events.visible_events())
        self.assertNotIn('Delivery', self.native.invoke('recall', {'query': 'Delivery'})[0])
        self.assertEqual(self.cons.status()['effective']['pending_chat'], 1)

    def test_correction_retires_only_the_sourced_revision_even_after_restart(self):
        self.env(None)
        for tool, field in [('trace_mem', 'bucket_id')]:
            self.store.append(self.chat.path, _msg_row(tool, 'user', 'Arrived', datetime.now().astimezone()))
            saved = self.native.invoke('hold', {'title': tool, 'content': 'Order placed'})[0]
            key = re.search(r'memory ([\w-]+)', saved)[1]
            change = {field: key, 'content': 'Delivered', 'sources': ['chat:' + tool]}
            self.assertEqual(self.native.invoke(tool, change)[1], '成功')
            self.native.invoke('hold', {'link_to': key, 'content': 'My own separate note.'})
            edit_message(self.chat, tool, 'Still in transit')
            with Memory(self.chat.cfg, self.store, self.chat.budget) as reopened:
                reply = NativeMemoryTools(reopened).invoke('read_memory', {'memory_id': key})[0]
                self.assertIn('Order placed', reply)
                self.assertIn('My own separate note.', reply)
                self.assertNotIn('Delivered', reply)

    def test_same_message_has_a_second_topic_and_continues_weeks_later(self):
        def model(messages, **kwargs):
            last = messages[-1]['content']
            if messages[-1]['role'] == 'user':
                self.assertIn('unreviewed_chat_days', last)
                self.assertNotIn('baking', last)
                return dream._tool_msg([('browse', 'dig_back', {'pending_only': True})]), 100, 10, 0, 'tool_calls'
            if 'Unreviewed chat' in last:
                self.assertIn('baking', last)
                ref = re.search(r'\[(chat:[\w-]+)\]', last)[1]
                return dream._tool_msg([('keep', 'hold', {'title': 'Baking', 'content': 'Planning to bake scones.',
                                                         'sources': [ref]})]), 100, 10, 0, 'tool_calls'
            self.assertIn('Saved memory', last)
            return dream._text_msg('Done.'), 100, 10, 0, 'stop'

        self.env(model)
        stamp = datetime.fromisoformat('2026-12-28T16:00:00+08:00')
        self.store.append(self.chat.path, _msg_row('plans', 'user', 'New headphones and a baking plan.', stamp))
        self.native.invoke('hold', {'title': 'Headphones', 'content': 'New headphones.', 'sources': ['chat:plans']})
        result = self.cons.run_once()
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.cons.status()['effective']['pending_chat'], 0)
        self.assertEqual(len(self.native.events.visible_events()), 2)
        self.store.append(self.chat.path, _msg_row('later', 'user', 'First scones!', stamp + timedelta(weeks=3)))
        result = self.native.invoke('recall', {'query': 'scones'})[0]
        key = re.search(r'Memory ID: ([\w-]+) \| Title: Baking', result)[1]
        reply, status, _ = self.native.invoke('hold', {'link_to': key, 'content': 'First scones!', 'sources': ['chat:later']})
        self.assertEqual(status, '成功', reply)
        text = self.native.invoke('read_memory', {'memory_id': key})[0]
        self.assertIn('Planning to bake', text)
        timeline = self.native.invoke('memory_timeline', {'event_id': json.loads(text)['event_id']})[0]
        self.assertIn('2026-12-28T16:00', timeline)
        self.assertIn('2027-01-18T16:00', timeline)
        self.assertIn('First scones!', text)

    def test_profile_citations_survive_restart_and_withdraw_with_their_own_sources(self):
        refs, receipts = [], []

        def model(messages, tools=None, **kwargs):
            if messages[-1]['role'] == 'user':
                prompt = next(m['content'] for m in messages if 'Current user message references' in (m.get('content') or ''))
                refs.append(re.findall(r'chat:[\w-]+', prompt)[-1])
                if len(refs) == 1:
                    return dream._text_msg('I see.'), 100, 10, 0, 'stop'
                calls = [('save', 'hold', {'title': 'Plants', 'content': 'Orchids arrived.', 'sources': refs[:1]}),
                         ('facts', 'jot_about_lan', {'section': 'facts', 'ops': [
                             {'op': 'add', 'text': 'Her orchid preference.', 'sources': refs[:1]},
                             {'op': 'add', 'text': 'Blue pots.', 'sources': refs[1:]},
                             {'op': 'add', 'text': 'Mixed old inference.', 'sources': refs}]})]
            elif messages[-1]['tool_call_id'] == 'facts':
                self.assertIn('Saved', messages[-1]['content'])
                mid = re.search(r'memory ([\w-]+)', messages[-2]['content'])[1]
                calls = [('grow', 'jot_about_lan', {'section': 'growth', 'ops': [
                    {'op': 'add', 'text': 'Our orchid tradition.', 'sources': ['memory:' + mid]},
                    {'op': 'add', 'text': 'I still love orchids.'}]})]
            else:
                receipts.append(messages[-1]['content'])
                return dream._text_msg('Blue it is.'), 100, 10, 0, 'stop'
            self.assertTrue({c[1] for c in calls} <= {t['function']['name'] for t in tools})
            return dream._tool_msg(calls), 100, 10, 0, 'tool_calls'

        self.env(model)
        self.chat.send('Orchids arrived.')
        self.chat.send('Blue pots please.')
        self.assertIn('Saved', receipts[-1])
        edit_message(self.chat, refs[0].split(':')[1], 'They were for a friend.')
        from veil.brain.learned_context import LearnedContext
        profile = LearnedContext(self.store.root, self.chat.cfg.id, self.chat.cfg.profile)
        view = profile.build_prompt()['stable']
        self.assertIn('Blue pots.', view)
        self.assertIn('I still love orchids.', view)
        self.assertNotIn('orchid tradition', view)
        self.assertNotIn('orchid preference', view)
        self.assertNotIn('Mixed old inference', view)
        self.assertNotIn('orchid tradition', str(profile.read_version_history()))
        rows = json.loads(profile.invoke('profile_sheet', {'section': 'facts'})[0])['sections']['facts']['entries']
        self.assertEqual([r['sources'] for r in rows], [refs[1:], refs[1:]])

    def test_long_chat_survives_another_night_and_pages_to_the_end(self):
        pages, receipts = [], []
        def model(messages, **kwargs):
            last = messages[-1]['content']
            if messages[-1].get('tool_call_id') == 'profile':
                old, = json.loads(last)['sections']['facts']['entries']
                tail = json.loads(next(m['content'] for m in reversed(messages[:-1]) if m['role'] == 'tool'))
                source = 'chat:' + tail['message_id'].removeprefix('chat:')
                return dream._tool_msg([('revision', 'jot_about_lan', {'section': 'facts', 'ops': [
                    {'op': 'replace', 'id': old['id'], 'text': 'She prefers roses.', 'sources': [source]}]})]), 100, 10, 0, 'tool_calls'
            if messages[-1].get('tool_call_id') == 'revision':
                receipts.append(last)
                return dream._text_msg('Done.'), 100, 10, 0, 'stop'
            if messages[-1]['role'] == 'user':
                if not json.loads(last)['pending_chat']:
                    return dream._text_msg('Nothing.'), 100, 10, 0, 'stop'
                args = {'pending_only': True}
            elif 'Unreviewed chat' in last:
                args = {'message_id': re.search(r'\[(chat:[\w-]+)\]', last)[1]}
            else:
                page = json.loads(last)
                pages.append(page['text'])
                if 'I prefer roses' in page['text']:
                    return dream._tool_msg([('profile', 'profile_sheet', {'section': 'facts'})]), 100, 10, 0, 'tool_calls'
                if len(pages) == 1 or page['next_offset'] is None:
                    return dream._text_msg('Done.'), 100, 10, 0, 'stop'
                args = {'message_id': page['message_id'], 'offset': page['next_offset'], 'version': page['version']}
            return dream._tool_msg([(str(len(messages)), 'dig_back', args)]), 100, 10, 0, 'tool_calls'

        self.env(model)
        self.chat.profile.invoke('jot_about_lan', {'section': 'facts', 'ops': [{'op': 'add', 'text': 'She prefers orchids.'}]})
        self.store.append(self.chat.path, _msg_row('long', 'user', 'long message ' * 1400 + 'TAIL: for a friend. I prefer roses.',
                                                   datetime.fromisoformat('2026-12-28T10:00:00+08:00')))
        result = self.cons.run_once()
        self.assertTrue(result['ok'], result)
        self.assertNotIn('TAIL', pages[0])
        self.cons._now = lambda: '2027-01-02T23:45:00+08:00'
        self.assertEqual(self.cons.status()['effective']['pending_chat'], 1)
        result = self.cons.run_once()
        self.assertTrue(result['ok'], result)
        self.assertIn('TAIL', pages[-1])
        self.assertIn('Saved', receipts[-1])
        self.assertEqual(self.chat.profile.read()['facts']['text'], 'She prefers roses.')
        self.assertEqual(self.cons.status()['effective']['pending_chat'], 0)

    def test_partial_dream_reads_cannot_be_completed_by_an_append_or_a_timeline_tail(self):
        steps = []
        def model(messages, **kwargs):
            if messages[-1]['role'] == 'user':
                card = json.loads(messages[-1]['content'])['new_memories'][0]
                if not steps:
                    call = ('read', 'read_memory', {'memory_id': card['memory_id'], 'limit': 115})
                elif len(steps) == 1:
                    call = ('tail', 'memory_timeline', {'event_id': card['event_id'], 'offset': 1})
                else:
                    call = ('all', 'read_memory', {'memory_id': card['memory_id']})
                steps.append(call[0])
                return dream._tool_msg([call]), 100, 10, 0, 'tool_calls'
            last = messages[-1]['content']
            if steps == ['read'] and 'next_offset' in last:
                page = json.loads(last)
                self.assertNotIn('UNSEEN', page['text'])
                return dream._tool_msg([('append', 'hold', {'link_to': page['memory_id'], 'content': 'New step.'})]), 100, 10, 0, 'tool_calls'
            if steps == ['read']:
                self.assertIn('appended', last)
            elif steps[-1] == 'tail':
                self.assertNotIn('UNSEEN', last)
            else:
                self.assertIn('UNSEEN', last)
                self.assertIn('New step.', last)
            return dream._text_msg('Reviewed.'), 100, 10, 0, 'stop'

        self.env(model)
        self.native.invoke('hold', {'title': 'Note', 'content': 'Opening ' * 40 + 'UNSEEN'})
        for pending in (1, 1, 0):
            result = self.cons.run_once()
            self.assertTrue(result['ok'], result)
            self.assertEqual(self.cons.status()['effective']['pending_memories'], pending)

    def test_appending_after_an_excerpt_never_unlocks_an_unread_remainder(self):
        self.env(None)
        saved = self.native.invoke('hold', {'title': 'Notebook', 'content': 'thick ' * 60 + 'original tail'})
        key = saved[0].memory_receipt[0]
        self.memory.surfaced_versions.clear()
        self.assertEqual(self.native.invoke('read_memory', {'memory_id': key, 'limit': 15})[1], '成功')
        self.assertEqual(self.native.invoke('hold', {'link_to': key, 'content': 'new paragraph'})[1], '成功')
        rewrite = {'bucket_id': key, 'content': 'revised full article'}
        self.assertEqual(self.native.invoke('trace_mem', rewrite)[1], '被拒绝')
        shown = self.native.invoke('read_memory', {'memory_id': key})[0]
        self.assertIn('original tail', shown)
        self.assertIn('new paragraph', shown)
        self.assertEqual(self.native.invoke('trace_mem', rewrite)[1], '成功')
        self.assertTrue(any('original tail' in v['body'] for v in self.native.panel_versions(key)))

    def test_removing_a_stage_keeps_independent_sourced_edits(self):
        self.env(None)
        for mode in ('patch', 'full'):
            a, b = mode + 'A', mode + 'B'
            first = self.native.invoke('hold', {'title': mode, 'content': 'Blue label.'})[0]
            for mid, content in [(a, 'Arrived.'), (b, 'Green label.')]:
                self.store.append(self.chat.path, _msg_row(mid, 'user', content, datetime.now().astimezone()))
            key = re.search(r'memory ([\w-]+)', first)[1]
            eid = re.search(r'event ([\w-]+)', first)[1]
            self.native.invoke('hold', {'link_to': key, 'content': 'Arrived.', 'sources': ['chat:' + a]})
            old = json.loads(self.native.invoke('read_memory', {'memory_id': key})[0])['text'].split('---\n')[-1]
            args = ({'bucket_id': key, 'old_str': 'Blue', 'new_str': 'Green'} if mode == 'patch'
                    else {'bucket_id': key, 'content': old.replace('Blue', 'Green')})
            reply, status, _ = self.native.invoke('trace_mem', dict(args, sources=['chat:' + b]))
            self.assertEqual(status, '成功', reply)
            self.assertIn('[chat:' + b + ']', self.native.invoke('memory_timeline', {'event_id': eid})[0])
            edit_message(self.chat, a, 'In transit')
            with Memory(self.chat.cfg, self.store, self.chat.budget) as reopened:
                again = NativeMemoryTools(reopened)
                text = again.invoke('read_memory', {'memory_id': key})[0]
                self.assertIn('Green label.', text)
                self.assertIn('[chat:' + b + ']', json.loads(text)['revision_sources'])
                self.assertNotIn('Arrived.', text)
                self.assertIn('[chat:' + b + ']', again.invoke('memory_timeline', {'event_id': eid})[0])

    def test_dated_sources_retry_and_interpretation(self):
        self.env(None)
        stamp = datetime.fromisoformat('2026-12-07T08:45:00+08:00')
        self.store.append(self.chat.path, _msg_row('parcel', 'user', 'Arrived!', stamp))
        first = self.native.invoke('hold', {'title': 'Order', 'content': 'Placed.'})[0]
        key = re.search(r'memory ([\w-]+)', first)[1]
        eid = re.search(r'event ([\w-]+)', first)[1]
        args = {'link_to': key, 'content': 'Arrived!', 'sources': ['chat:parcel'], 'interpretation': 'happy'}
        self.assertEqual(self.native.invoke('hold', args)[1], '成功')
        replay = self.native.invoke('hold', dict(args, title='Delivery'))[0]
        self.assertIn('already saved', replay)
        update, status, _ = self.native.invoke('hold', dict(args, interpretation='elated'))
        self.assertEqual(status, '成功', update)
        self.assertNotIn('appended', update)
        body = self.memory.content_for(key)
        self.assertEqual(body.count('Arrived!'), 1)
        self.assertIn('12-07 08:45', body)
        self.assertIn('elated', body)
        self.assertNotIn('happy', body)
        rewrite, status, _ = self.native.invoke('trace_mem', {'bucket_id': key, 'content': 'I was elated that it arrived.'})
        self.assertEqual(status, '成功', rewrite)
        self.assertIn('elated', self.native.invoke('memory_timeline', {'event_id': eid})[0])
        self.assertTrue(any('happy' in v['body'] for v in self.native.panel_versions(key)))

    def test_replayed_interpretation_does_not_grant_unseen_edits(self):
        self.env(None)
        self.store.append(self.chat.path, _msg_row('parcel', 'user', 'Arrived!', datetime.now().astimezone()))
        args = {'title': 'Order', 'content': 'The parcel arrived.', 'sources': ['chat:parcel'], 'interpretation': 'relieved'}
        key = self.native.invoke('hold', args)[0].memory_receipt[0]
        rewrite = {'bucket_id': key, 'content': 'replacement'}
        self.memory.surfaced_versions.clear()
        self.native.invoke('read_memory', {'memory_id': key, 'limit': 5})
        for feeling in ('relieved', 'surprised'):
            reply, status, _ = self.native.invoke('hold', dict(args, interpretation=feeling, link_to=key))
            self.assertEqual(status, '成功', reply)
            self.assertEqual(self.native.invoke('trace_mem', rewrite)[1], '被拒绝')

        self.native.invoke('read_memory', {'memory_id': key})
        commit = self.native.events.record

        def edit_before_receipt(*a, **kw):
            saved = commit(*a, **kw)
            self.assertTrue(self.native.panel_edit(key, {'title': 'My corrected title'})[0])
            return saved

        with patch.object(self.native.events, 'record', side_effect=edit_before_receipt):
            reply, status, _ = self.native.invoke('hold', dict(args, interpretation='curious'))
        self.assertEqual(status, '成功', reply)
        self.assertEqual(self.native.invoke('trace_mem', rewrite)[1], '被拒绝')
        self.assertEqual(self.memory.title_for(key), 'My corrected title')

    def test_daytime_source_outside_history_is_available_until_deleted(self):
        self.env(lambda *a, **kw: (dream._text_msg('Thanks!'), 100, 10, 0, 'stop'))
        recent = self.chat.experience = ExperienceMemory(self.chat.cfg, self.store, self.chat.budget,
                                                         self.memory, load_experience_settings({'enabled': True}))
        self.chat.send('A small update.', message_id='daytime')
        self.assertIn('[chat:daytime]', recent.context()['content'])
        self.assertIsNone(recent.context(history=self.chat.history_events))
        recent.set_enabled(False)
        self.assertIsNone(recent.context())
        recent.set_enabled(True)
        delete_messages(self.chat, ['daytime'])
        self.assertIsNone(recent.context())

    def test_nearby_clue_cannot_confirm_an_agreement(self):
        self.env(None)
        self.store.append(self.chat.path, _msg_row('ball', 'user', 'I bought a ball.', datetime.now().astimezone()))
        saved = self.native.invoke('hold', {'title': 'Painting', 'content': 'I want to paint.'})[0]
        eid = re.search(r'event ([\w-]+)', saved)[1]
        self.assertIn('nearby clue', self.native.invoke('memory_timeline', {'event_id': eid})[0])
        self.chat.profile.invoke('profile_sheet', {'section': 'relationship'})
        self.chat.profile.invoke('jot_about_lan', {'section': 'relationship', 'ops': [
            {'op': 'add', 'status': 'confirmed', 'text': 'We agreed to paint every Sunday.', 'sources': ['event:' + eid]}]})
        self.assertFalse(any(r['status'] == 'confirmed' for r in self.chat.profile.read()['relationship']['items']))

    def test_repeated_source_across_tools_and_permanent_deletion(self):
        self.env(None)
        self.store.append(self.chat.path, _msg_row('parcel', 'user', 'Parcel arrived and I made tea.', datetime.now().astimezone()))
        args = {'title': 'Order', 'content': 'Arrived.', 'sources': ['chat:parcel']}
        receipt = self.native.invoke('hold', args)[0]
        key = re.search(r'memory ([\w-]+)', receipt)[1]
        self.assertIn('already saved', self.native.invoke('hold', dict(args, link_to=key))[0])
        self.assertEqual(self.memory.content_for(key).count('Arrived.'), 1)
        self.assertTrue(self.native.panel_delete(key)[0])
        self.assertEqual(self.native.invoke('hold', args)[1], '被拒绝')
        tea, status, _ = self.native.invoke('hold', dict(args, title='Tea', content='Made tea.'))
        self.assertEqual(status, '成功')
        tea_id = re.search(r'memory ([\w-]+)', tea)[1]
        for tool, field in [('trace_mem', 'bucket_id')]:
            self.assertEqual(self.native.invoke(tool, {**args, field: tea_id})[1], '被拒绝')
        self.assertEqual(self.memory.content_for(tea_id), 'Made tea.')

    def test_two_independent_edits_and_a_long_body(self):
        self.env(None)
        for ref in 'AB':
            self.store.append(self.chat.path, _msg_row(ref, 'user', ref, datetime.now().astimezone()))
        first = self.native.invoke('hold', {'title': 'Parcel', 'content': 'Waiting. Blue.' + ' details' * 1500})[0]
        key = re.search(r'memory ([\w-]+)', first)[1]
        self.native.invoke('hold', {'link_to': key, 'content': 'more ' * 1600})
        for ref, old, new in [('A', 'Waiting', 'Arrived'), ('B', 'Blue', 'Red')]:
            reply, status, _ = self.native.invoke('trace_mem', {
                'bucket_id': key, 'old_str': old, 'new_str': new, 'sources': ['chat:' + ref]})
            self.assertEqual(status, '成功', reply)
        self.assertTrue(self.memory.content_for(key).startswith('Arrived. Red.'))
        edit_message(self.chat, 'A', 'Not yet')
        self.assertTrue(self.memory.content_for(key).startswith('Waiting. Red.'))
        delete_messages(self.chat, ['B'])
        self.assertTrue(self.memory.content_for(key).startswith('Waiting. Blue.'))

    def test_unlinked_legacy_edits_keep_sources_and_plain_body(self):
        from test_memory import seed_brain_memory
        self.env(None)
        key = 'legacy'
        seed_brain_memory(self.memory, key, 'Pending. Red.', title='Legacy')
        self.native.invoke('read_memory', {'memory_id': key})
        for ref, old, new in [('A', 'Pending', 'Arrived'), ('B', 'Red', 'Blue')]:
            self.store.append(self.chat.path, _msg_row(ref, 'user', new, datetime.now().astimezone()))
            result, status, _ = self.native.invoke('trace_mem', {'bucket_id': key, 'old_str': old, 'new_str': new,
                                                                 'sources': ['chat:' + ref]})
            self.assertEqual(status, '成功', result)
        edit_message(self.chat, 'A', 'Not yet')
        self.assertEqual(self.memory.content_for(key), 'Pending. Blue.')
        self.assertEqual(json.loads(self.native.invoke('read_memory', {'memory_id': key})[0])['revision_sources'], ['[chat:B]'])
        edit_message(self.chat, 'B', 'Not blue')
        self.assertEqual(self.memory.content_for(key), 'Pending. Red.')

    def test_revision_and_append_share_exact_replay_identity(self):
        self.env(None)
        receipt = self.native.invoke('hold', {'title': 'Parcel', 'content': 'Pending.'})[0]
        key = re.search(r'memory ([\w-]+)', receipt)[1]
        for tool in ('trace_mem',):
            body = f'Arrived via {tool}.'
            self.store.append(self.chat.path, _msg_row(tool, 'user', body, datetime.now().astimezone()))
            args = {'content': body, 'sources': ['chat:' + tool]}
            change = {'bucket_id' if tool == 'trace_mem' else 'target_id': key}
            self.assertEqual(self.native.invoke(tool, {**change, **args})[1], '成功')
            self.assertIn('already saved', self.native.invoke('hold', dict(args, link_to=key))[0])
            self.assertIn('already saved', self.native.invoke('hold', dict(args, title='Duplicate'))[0])
            self.assertEqual(len(self.native.events.visible_events()), 1)
            self.assertEqual(self.memory.content_for(key), body)

    def test_batch_keeps_uncited_messages_as_clues(self):
        def model(messages, **kw):
            if messages[-1]['role'] == 'user':
                self.assertIn('chat:tea', str(messages))
                return dream._tool_msg([('save', 'hold', {'title': 'Order', 'content': 'Stickers arrived.'})]), 100, 10, 0, 'tool_calls'
            return dream._text_msg('Good.'), 100, 10, 0, 'stop'
        self.env(model)
        batch = [{'content': 'Stickers arrived.', 'message_id': 'parcel'}, {'content': 'Tea tasted good.', 'message_id': 'tea'}]
        self.chat.send('Stickers arrived.\nTea tasted good.', user_events=batch)
        edit_message(self.chat, 'tea', 'Coffee tasted good.')
        self.assertIn('Stickers arrived.', self.native.invoke('recall', {'query': 'Stickers'})[0])

    def test_startup_repairs_ownership_without_rewriting_the_current_body(self):
        self.env(None)
        reply = self.native.invoke('hold', {'title': 'Letter', 'content': 'Posted.'})[0]
        key = re.search(r'memory ([\w-]+)', reply)[1]
        self.native.invoke('trace_mem', {'bucket_id': key, 'content': 'Posted. I am proud.'})
        with closing(brain_writer.connect_write(self.memory.brain_authority.db_path)) as db, brain_writer._write_tx(db):
            brain_events.upsert_event(db, {'event_id': 'other', 'memory_id': key, 'status': 'open', 'stage_count': 2},
                                      commit=False, ensure=False)
            brain_events.upsert_stage(db, {'event_id': 'other', 'stage_id': 'extra', 'state': 'committed', 'text': 'Extra.'},
                                      commit=False, ensure=False)
        with Memory(self.chat.cfg, self.store, self.chat.budget) as reopened:
            tool = NativeMemoryTools(reopened)
            current = json.loads(tool.invoke('read_memory', {'memory_id': key})[0])
            self.assertIn('I am proud.', current['text'])
            self.assertIn('Extra.', tool.invoke('memory_timeline', {'event_id': current['event_id']})[0])

    def test_append_does_not_create_an_unrestorable_version(self):
        self.env(None)
        receipt = self.native.invoke('hold', {'title': 'Diary', 'content': '春' * 4200})[0]
        key = re.search(r'memory ([\w-]+)', receipt)[1]
        for char in '夏秋':
            self.assertEqual(self.native.invoke('hold', {'link_to': key, 'content': char * 4200})[1], '成功')
        before = self.memory.content_for(key)
        self.assertEqual(self.native.invoke('hold', {'link_to': key, 'content': '冬' * 4200})[1], '被拒绝')
        self.assertEqual(self.memory.content_for(key), before)
        self.assertTrue(self.native.panel_restore_version(key, 0)[0])

    def test_independent_whole_rewrites_and_later_append(self):
        self.env(None)
        for ref in ('A', 'B'):
            self.store.append(self.chat.path, _msg_row(ref, 'user', ref, datetime.now().astimezone()))
        first = self.native.invoke('hold', {'title': 'Parcel', 'content': 'Waiting. Blue.'})[0]
        key = re.search(r'memory ([\w-]+)', first)[1]
        for ref, new in [('A', 'Arrived. Blue.'), ('B', 'Arrived. Green.')]:
            self.assertEqual(self.native.invoke('trace_mem', {'bucket_id': key, 'content': new, 'sources': ['chat:' + ref]})[1], '成功')
        self.native.invoke('hold', {'link_to': key, 'content': 'Free stickers.'})
        edit_message(self.chat, 'A', 'Waiting')
        with Memory(self.chat.cfg, self.store, self.chat.budget) as reopened:
            body = reopened.content_for(key)
            self.assertIn('Waiting. Green.', body)
            self.assertNotIn('Arrived.', body)
            self.assertIn('Free stickers.', body)

    def test_undo_deletion_preserves_other_edit_and_noop_does_not_claim_its_source(self):
        self.env(None)
        for ref in 'ABC':
            self.store.append(self.chat.path, _msg_row(ref, 'user', ref, datetime.now().astimezone()))
        receipt = self.native.invoke('hold', {'title': 'Parcel', 'content': 'They have not arrived. Blue.'})[0]
        key = re.search(r'memory ([\w-]+)', receipt)[1]
        for ref, old, new in [('A', 'not ', ''), ('B', 'Blue', 'Green')]:
            result, status, _ = self.native.invoke('trace_mem', {'bucket_id': key, 'old_str': old, 'new_str': new,
                                                                 'sources': ['chat:' + ref]})
            self.assertEqual(status, '成功', result)
        repeated = {'bucket_id': key, 'content': 'They have arrived. Green.', 'sources': ['chat:C']}
        self.assertIn('nothing was written', self.native.invoke('trace_mem', repeated)[0])
        edit_message(self.chat, 'C', 'Changed')
        self.assertEqual(self.memory.content_for(key), 'They have arrived. Green.')
        edit_message(self.chat, 'A', 'Correction')
        self.assertEqual(self.memory.content_for(key), 'They have not arrived. Green.')

    def test_user_text_survives_and_title_only_revision_can_be_withdrawn(self):
        from test_memory import seed_brain_memory
        self.env(None)
        self.store.append(self.chat.path, _msg_row('A', 'user', 'Delivered', datetime.now().astimezone()))
        seed_brain_memory(self.memory, 'old', 'Waiting.', title='Legacy')
        self.native.invoke('read_memory', {'memory_id': 'old'})
        self.native.invoke('trace_mem', {'bucket_id': 'old', 'old_str': 'Waiting', 'new_str': 'Delivered', 'sources': ['chat:A']})
        self.assertTrue(self.native.panel_edit('old', {'content': 'My own note: Delivered.'})[0])
        receipt = self.native.invoke('hold', {'title': 'Original', 'content': 'Waiting.'})[0]
        key = re.search(r'memory ([\w-]+)', receipt)[1]
        self.assertEqual(self.native.invoke('trace_mem', {'bucket_id': key, 'title': 'Delivered now', 'sources': ['chat:A']})[1], '成功')
        self.assertIn('[chat:A]', self.native.invoke('read_memory', {'memory_id': key})[0])
        edit_message(self.chat, 'A', 'Not yet')
        self.assertEqual(self.memory.content_for('old'), 'My own note: Delivered.')
        self.assertEqual(self.memory.content_for(key), 'Waiting.')
        self.assertEqual(self.memory.title_for(key), 'Original')

    def test_withdrawing_two_sources_does_not_revive_the_first_title_or_reason(self):
        self.env(None)
        saved = self.native.invoke('hold', {'title': 'Order', 'content': 'Waiting.'})[0]
        key = saved.memory_receipt[0]
        for ref, title in [('A', 'Shipped'), ('B', 'Delivered')]:
            self.store.append(self.chat.path, _msg_row(ref, 'user', title, datetime.now().astimezone()))
            self.native.invoke('read_memory', {'memory_id': key})
            reply, status, _ = self.native.invoke('trace_mem', {
                'bucket_id': key, 'title': title, 'why_remembered': title, 'sources': ['chat:' + ref]})
            self.assertEqual(status, '成功', reply)
        delete_messages(self.chat, ['A'])
        self.assertEqual(self.memory.title_for(key), 'Delivered')
        delete_messages(self.chat, ['B'])
        card = self.memory.visible_records([key])[key]
        self.assertEqual((card['title'], card['why_remembered'] or ''), ('Order', ''))

    def test_dream_merge_inherits_revision_sources_and_withdraws_them(self):
        def model(messages, **kwargs):
            directory = json.loads(messages[2]['content'])
            ids = {m['title']: m['memory_id'] for m in directory['new_memories']}
            if messages[-1]['role'] == 'user':
                return dream._tool_msg([(k, 'read_memory', {'memory_id': v}) for k, v in ids.items()]), 100, 10, 0, 'tool_calls'
            if messages[-1]['tool_call_id'] != 'merge':
                self.assertIn('[chat:arrival]', str(messages))
                return dream._tool_msg([('merge', 'trace_mem', {'bucket_id': ids['Gift'], 'merge_ids': [ids['Order']],
                                        'content': 'Picked a gift. The parcel arrived.'})]), 100, 10, 0, 'tool_calls'
            self.assertIn('Merged and archived', messages[-1]['content'])
            return dream._text_msg('Merged.'), 100, 10, 0, 'stop'
        self.env(model)
        keys = {}
        for title in ['Order', 'Gift']:
            reply = self.native.invoke('hold', {'title': title, 'content': 'Picked a ' + title})[0]
            keys[title] = re.search(r'memory ([\w-]+)', reply)[1]
        self.store.append(self.chat.path, _msg_row('arrival', 'user', 'Arrived!', datetime.now().astimezone()))
        self.native.invoke('trace_mem', {'bucket_id': keys['Order'], 'content': 'The parcel arrived.', 'sources': ['chat:arrival']})
        result = self.cons.run_once()
        self.assertTrue(result['ok'], result)
        self.assertIn('[chat:arrival]', self.native.invoke('read_memory', {'memory_id': keys['Gift']})[0])
        edit_message(self.chat, 'arrival', 'Still waiting.')
        with Memory(self.chat.cfg, self.store, self.chat.budget) as reopened:
            self.assertNotIn('arrived', reopened.content_for(keys['Gift']))

    def test_rephrased_fact_never_survives_its_source(self):
        self.env(None)
        for ref, message in [('A', 'Delivered Tuesday'), ('B', 'My favorite is blue')]:
            self.store.append(self.chat.path, _msg_row(ref, 'user', message, datetime.now().astimezone()))
        for field in ('link_to', 'bucket_id'):
            receipt = self.native.invoke('hold', {'title': 'Order', 'content': 'Ordered.'})[0]
            key = re.search(r'memory ([\w-]+)', receipt)[1]
            self.native.invoke('hold' if field == 'link_to' else 'trace_mem', {field: key, 'content': 'My stickers were delivered on Tuesday.', 'sources': ['chat:A']})
            self.native.invoke('trace_mem', {'bucket_id': key, 'content': 'On Tuesday, the stickers were delivered. I like blue.',
                                        'sources': ['chat:B']})
            edit_message(self.chat, 'A', 'In transit: ' + field)
            text = self.native.invoke('read_memory', {'memory_id': key})[0]
            self.assertIn('[chat:B]', text)
            self.assertNotIn('delivered', text)
            edit_message(self.chat, 'B', 'Corrected color: ' + field)
            with Memory(self.chat.cfg, self.store, self.chat.budget) as reopened:
                self.assertNotIn('delivered', reopened.content_for(key))

    def test_dream_can_recover_an_independent_source_after_a_mixed_rewrite_is_withdrawn(self):
        def model(messages, **kwargs):
            last = messages[-1]
            if last['role'] == 'user':
                card, = json.loads(last['content'])['new_memories']
                call = ('read', 'read_memory', {'memory_id': card['memory_id']})
            elif last['tool_call_id'] == 'read':
                card = json.loads(last['content'])
                self.assertNotIn('delivered', card['text'])
                ref, = card['revision_sources']
                call = ('source', 'dig_back', {'message_id': ref.strip('[]')})
            elif last['tool_call_id'] == 'source':
                self.assertIn('My favorite is blue', last['content'])
                card = json.loads(next(m['content'] for m in messages if m.get('tool_call_id') == 'read'))
                call = ('remember', 'hold', {'link_to': card['memory_id'], 'content': 'Blue is her favorite.',
                                              'sources': [card['revision_sources'][0].strip('[]')]})
            else:
                self.assertIn('appended', last['content'])
                return dream._text_msg('Done.'), 100, 10, 0, 'stop'
            return dream._tool_msg([call]), 100, 10, 0, 'tool_calls'

        self.env(model)
        receipt = self.native.invoke('hold', {'title': 'Parcel', 'content': 'Ordered.'})[0]
        key = re.search(r'memory ([\w-]+)', receipt)[1]
        for ref, content in [('A', 'Arrived'), ('B', 'My favorite is blue')]:
            self.store.append(self.chat.path, _msg_row(ref, 'user', content, datetime.now().astimezone()))
        self.native.invoke('hold', {'link_to': key, 'content': 'Arrived.', 'sources': ['chat:A']})
        self.native.invoke('trace_mem', {'bucket_id': key, 'content': 'The blue ones she likes were delivered.', 'sources': ['chat:B']})
        edit_message(self.chat, 'A', 'Still in transit.')
        result = self.cons.run_once()
        self.assertTrue(result['ok'], result)
        self.assertIn('Blue is her favorite.', self.memory.content_for(key))
        self.assertNotIn('delivered', self.memory.content_for(key))

    def test_promote_then_withdraw_does_not_copy_the_retracted_fact_into_the_first_stage(self):
        from test_memory import seed_brain_memory
        self.env(None)
        key = 'legacy'
        seed_brain_memory(self.memory, key, 'Ordered.', title='Parcel')
        for mid in ('A', 'B'):
            self.store.append(self.chat.path, _msg_row(mid, 'user', mid, datetime.now().astimezone()))
        self.native.invoke('read_memory', {'memory_id': key})
        self.native.invoke('trace_mem', {'bucket_id': key, 'content': 'Delivered.', 'sources': ['chat:A']})
        self.native.invoke('hold', {'link_to': key, 'content': 'Blue.', 'sources': ['chat:B']})
        delete_messages(self.chat, ['A'])
        with Memory(self.chat.cfg, self.store, self.chat.budget) as reopened:
            tool = NativeMemoryTools(reopened)
            current = json.loads(tool.invoke('read_memory', {'memory_id': key})[0])
            timeline = tool.invoke('memory_timeline', {'event_id': current['event_id']})[0]
            self.assertIn('Ordered.', timeline)
            self.assertIn('Blue.', timeline)
            self.assertNotIn('Delivered.', timeline)

    def test_activity_refs_must_be_real_and_visible(self):
        self.env(None)
        wake = '2026-12-07T09:00:00+08:00'
        args = {'title': 'Visit', 'content': 'Visited.', 'sources': ['autonomy:' + wake]}
        self.assertEqual(self.native.invoke('hold', args)[1], '被拒绝')
        self.store.append('probe/autonomy.jsonl', {'started_at': wake, 'withdrawn': True})
        self.assertEqual(self.native.invoke('hold', args)[1], '被拒绝')
        real = '2026-12-08T10:30:00+08:00'
        self.store.append('probe/autonomy.jsonl', {'started_at': real, 'finished_at': '2026-12-08T10:31:00+08:00',
                                                 'decision': 'Visited.', 'result': '完成'})
        reply, status, _ = self.native.invoke('hold', dict(args, sources=['autonomy:' + real]))
        self.assertEqual(status, '成功', reply)
        eid = re.search(r'event ([\w-]+)', reply)[1]
        timeline = self.native.invoke('memory_timeline', {'event_id': eid})[0]
        self.assertIn('autonomy:' + real, timeline)
        self.assertIn('2026-12-08', timeline)

    def test_growth_can_cite_a_live_exploration_without_claiming_success(self):
        seen = []
        def model(messages, tools=None, **kwargs):
            if messages[-1]['role'] == 'user':
                context = '\n'.join(m['content'] for m in messages if m['role'] == 'system')
                if 'I liked experimenting' in context:
                    seen.append(context)
                    return dream._text_msg('Thinking.'), 100, 10, 0, 'stop'
                ref = re.search(r'Current activity reference: (autonomy:\S+)', context)[1]
                self.assertIn('jot_about_lan', {t['function']['name'] for t in tools})
                return dream._tool_msg([('growth', 'jot_about_lan', {'section': 'growth', 'ops': [
                    {'op': 'add', 'text': 'I liked experimenting even though it failed.', 'sources': [ref]}]})]), 100, 10, 0, 'tool_calls'
            seen.append(messages[-1]['content'])
            return dream._text_msg('Done.'), 100, 10, 0, 'stop'

        self.env(model)
        with self.chat.background_turn('2026-12-29T11:10:00+08:00', run_budget=Decimal('1')):
            self.chat.send('wake', autonomy=True, persist_user=False)
        self.assertIn('Saved', seen[-1])
        self.chat.send('Hi.')
        self.assertIn('I liked experimenting', seen[-1])

    def test_wake_uses_actual_completed_receipts(self):
        def model(messages, **kwargs):
            if messages[-1]['role'] == 'user':
                return dream._tool_msg([('log', 'my_log', {})]), 100, 10, 0, 'tool_calls'
            if 'Saved memory' not in messages[-1]['content']:
                return dream._tool_msg([('save', 'hold', {'title': 'Log', 'content': 'Checked my activity.'})]), 100, 10, 0, 'tool_calls'
            return dream._text_msg('Done.'), 100, 10, 0, 'stop'

        self.env(model)
        wake = '2026-12-29T11:10:00+08:00'
        with self.chat.background_turn(wake, run_budget=Decimal('1')):
            self.chat.send('wake', autonomy=True, persist_user=False)
        result = self.native.invoke('recall', {'query': 'activity'})[0]
        event = re.search(r'event_id: ([\w-]+)', result)[1]
        timeline = self.native.invoke('memory_timeline', {'event_id': event})[0]
        self.assertIn('autonomy:' + wake, timeline)
        self.assertIn('tool:my_log, 成功): my_log', timeline)
        stage = re.search(r'\[(s-[\w-]+)\]', timeline)[1]
        source = re.search(r'Memory ID: ([\w-]+)', result)[1]
        receipt = self.native.invoke('hold', {'title': 'Other', 'content': 'Another subject.'})[0]
        target = re.search(r'memory ([\w-]+)', receipt)[1]
        for key in (source, target):
            self.native.invoke('read_memory', {'memory_id': key})
        moved = self.native.invoke('trace_mem', {'bucket_id': source, 'move_stage': stage, 'move_to': target})
        self.assertEqual(moved[1], '成功', moved)
        self.native.invoke('read_memory', {'memory_id': target})  # Moving stages reassembles the destination's text.
        split = self.native.invoke('trace_mem', {'bucket_id': target, 'split_stages': [stage], 'title': 'Activity'})
        self.assertEqual(split[1], '成功', split)
        eid = re.search(r'event ([\w-]+)', split[0])[1]
        self.assertIn('autonomy:' + wake, self.native.invoke('memory_timeline', {'event_id': eid})[0])


class Stage1AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = Store(self.root)
        self.cfg = _make_cfg(self.root)
        self.now = datetime(2026, 12, 29, 15, 0, 0).astimezone()
        self.budget = Budget(self.store, clock=lambda: self.now.isoformat(timespec='seconds'))
        self.memory = Memory(self.cfg, self.store, self.budget)
        self.native = NativeMemoryTools(self.memory, max_result_bytes=8192)
        self.events = self.native.events

    def tearDown(self):
        self.memory.__exit__(None, None, None)
        self._tmp.cleanup()

    def _append_chat(self, *rows):
        for row in rows:
            self.store.append(f'{self.cfg.id}/chat.jsonl', row)

    # ------------------------------------------------------------------
    # Scenario 1 & 5: Sticker arrival + no mis-merge + idempotent retry + 0 LLM calls
    # ------------------------------------------------------------------
    def test_sticker_arrival_updates_original_immediately_and_survives_restart(self):
        t1 = self.now - timedelta(days=2)
        self._append_chat(
            _msg_row('m-buy-1', 'user', '刚下单了两张猫咪贴纸，好期待！', t1),
            _msg_row('m-buy-2', 'assistant', '等到了给我看看。', t1 + timedelta(seconds=10)),
        )
        tok = turn_provenance.set({'kind': 'chat', 'message_ids': ['m-buy-1']})
        try:
            reply1, state1, _ = self.native.invoke('hold', {
                'title': '买猫咪贴纸',
                'content': '12月27日，Lan 下单了两张猫咪贴纸，很期待到货。',
            })
        finally:
            turn_provenance.reset(tok)
        self.assertEqual(state1, '成功', reply1)
        mid = reply1.memory_receipt[0]

        # Same-operation duplicate retry must be idempotent (no duplicate memory).
        tok = turn_provenance.set({'kind': 'chat', 'message_ids': ['m-buy-1']})
        try:
            dup_reply, dup_state, _ = self.native.invoke('hold', {
                'title': '买猫咪贴纸',
                'content': '12月27日，Lan 下单了两张猫咪贴纸，很期待到货。',
            })
        finally:
            turn_provenance.reset(tok)
        self.assertEqual(dup_state, '成功', dup_reply)
        self.assertIn('already saved', dup_reply)

        # Simulate leaving recent chat + restarting fresh Memory/NativeMemoryTools BEFORE Dream runs.
        fresh_memory = Memory(self.cfg, self.store, self.budget)
        fresh_native = NativeMemoryTools(fresh_memory, max_result_bytes=8192)
        fresh_exp = ExperienceMemory(
            self.cfg, self.store, self.budget, fresh_memory,
            load_experience_settings(self.cfg.memory['experience']),
        )
        try:
            # Peter sees the memory ID naturally via recent-experience context (no pre-fed invisible ID!).
            entries = []
            ctx = fresh_exp.context(entries=entries)
            self.assertIsNotNone(ctx)
            self.assertIn(f'[memory_id:{mid}]', ctx['content'])

            fresh_memory.context('', include_opening=False)
            fresh_memory.bind_recall_request('sticker')
            fresh_memory.stage_recall_attempt([ctx], 'sticker', ctx, entries)
            fresh_memory.receive_recall('sticker')

            # Turn 2: Sticker arrives. Peter appends directly via hold(link_to=mid) WITHOUT needing title.
            self._append_chat(_msg_row('m-arr-1', 'user', '猫咪贴纸到货啦！质感超好！', self.now))
            tok = turn_provenance.set({'kind': 'chat', 'message_ids': ['m-arr-1']})
            try:
                reply2, state2, _ = fresh_native.invoke('hold', {
                    'link_to': mid,
                    'content': '12月29日，猫咪贴纸到货了，质感超好，Lan 很开心。',
                })
            finally:
                turn_provenance.reset(tok)
            self.assertEqual(state2, '成功', reply2)
            self.assertEqual(reply2.memory_receipt[0], mid)

            # A similar but separate order must NOT be auto-merged by program scoring.
            reply3, state3, _ = fresh_native.invoke('hold', {
                'title': '买狗狗贴纸',
                'content': '12月29日，又下单了另一家店的狗狗贴纸。',
            })
            self.assertEqual(state3, '成功', reply3)
            other_mid = reply3.memory_receipt[0]
            self.assertNotEqual(other_mid, mid)
        finally:
            fresh_memory.__exit__(None, None, None)

        # Restart a third time BEFORE Dream runs: original memory immediately has BOTH purchase and arrival.
        verify_memory = Memory(self.cfg, self.store, self.budget)
        verify_native = NativeMemoryTools(verify_memory, max_result_bytes=8192)
        try:
            body = verify_memory.content_for(mid)
            self.assertIn('下单了两张猫咪贴纸', body)
            self.assertIn('猫咪贴纸到货了，质感超好', body)
            recall_text, rstate, _ = verify_native.invoke('recall', {'query': '猫咪贴纸'})
            self.assertEqual(rstate, '成功')
            self.assertIn(mid, recall_text)
            self.assertIn('质感超好', recall_text)
            eid = verify_native.events.event_for_memory(mid)
            tl, tl_state, _ = verify_native.invoke('memory_timeline', {'event_id': eid})
            self.assertEqual(tl_state, '成功')
            self.assertIn('[chat:m-buy-1]', tl)
            self.assertIn('[chat:m-arr-1]', tl)
            # Zero background / grouping / story LLM calls throughout!
            self.assertFalse(self.store.read('costs.jsonl'))
        finally:
            verify_memory.__exit__(None, None, None)

    def test_legacy_db_story_pending_archived_divergence_locks_and_interruption(self):
        db_path = self.memory.brain_authority.db_path
        # 4a. Seed the normalized legacy story and both original stages.
        r1, _, _ = self.native.invoke('hold', {'title': '旧库事件', 'content': '旧阶段一：出发。'})
        mid_legacy = r1.memory_receipt[0]
        eid_legacy = self.events.event_for_memory(mid_legacy)
        with write_lock(self.store, self.cfg.id), closing(brain_writer.connect_write(db_path)) as db:
            with brain_writer._write_tx(db):
                ev = brain_events.read_rows(db, 'events', eid_legacy)[0]
                s1 = brain_events.read_rows(db, 'event-stages', eid_legacy)[0]
                s2 = {
                    'stage_id': 's-legacy-uncovered', 'event_id': eid_legacy, 'state': 'committed',
                    'at': self.now.isoformat(), 'saved_at': self.now.isoformat(), 'at_known': True,
                    'text': '旧阶段二：未合并的新进展。',
                }
                brain_events.upsert_stage(db, s2, commit=False, ensure=False)
                brain_events.upsert_event(db, {
                    **ev, 'story': '旧阶段一：出发。\n\n旧阶段二：未合并的新进展。',
                    'story_coverage': [s1['stage_id']], 'stage_count': 2,
                }, commit=False, ensure=False)

        # Legacy unconsolidated stage MUST be immediately readable everywhere (zero LLM rebuild)!
        self.assertIn('旧阶段二：未合并的新进展', self.memory.content_for(mid_legacy))
        rm_text, rm_state, _ = self.native.invoke('read_memory', {'memory_id': mid_legacy})
        self.assertEqual(rm_state, '成功')
        self.assertIn('旧阶段二：未合并的新进展', rm_text)
        self.assertIn('旧阶段二：未合并的新进展', self.events.detail(eid_legacy)['story'])

        found = brain_read.query_library(db_path, q='未合并的新进展')
        self.assertEqual([r['memory_id'] for r in found['items']], [mid_legacy])

        self._append_chat(_msg_row('rename', 'user', 'Rename', self.now))
        renamed = self.native.invoke('trace_mem', {'bucket_id': mid_legacy, 'title': 'Renamed', 'sources': ['chat:rename']})
        self.assertEqual(renamed[1], '成功', renamed)
        self.events.retire_chat_drafts(['rename'])
        self.assertEqual(self.memory.title_for(mid_legacy), '旧库事件')
        self.assertIn('旧阶段二：未合并的新进展', self.memory.content_for(mid_legacy))

        # 4b. Seed a legacy ARCHIVED memory where memories.body and events.story diverged: BOTH preserved!
        r_arch, _, _ = self.native.invoke('hold', {'title': '旧归档分歧', 'content': '归档原始正文A'})
        mid_arch = r_arch.memory_receipt[0]
        eid_arch = self.events.event_for_memory(mid_arch)
        self.assertTrue(self.native.panel_archive(mid_arch)[0])
        with write_lock(self.store, self.cfg.id), closing(brain_writer.connect_write(db_path)) as db:
            with brain_writer._write_tx(db):
                db.execute('UPDATE events SET story=? WHERE event_id=?', ('旧归档故事原稿B', eid_arch))
        lib = brain_read.query_library(db_path, exact_id=mid_arch, status='all')
        item = lib['items'][0]
        self.assertEqual(item['body'], '归档原始正文A')
        self.assertEqual(item['archived_story'], '旧归档故事原稿B')
        self.assertTrue(self.native.panel_unarchive(mid_arch)[0])
        self.native.invoke('read_memory', {'memory_id': mid_arch})
        self.assertEqual(self.native.invoke('trace_mem', {'bucket_id': mid_arch, 'content': '新正文C'})[1], '成功')
        self.assertTrue({'归档原始正文A', '旧归档故事原稿B'} <= {v['body'] for v in self.native.panel_versions(mid_arch)})

        # 4c. Locked memory: cannot overwrite via trace_mem; hold(link_to=locked, title=...) creates separate linked memory!
        r_lock, _, _ = self.native.invoke('hold', {'title': '锁定原件', 'content': '不要改我。'})
        mid_lock = r_lock.memory_receipt[0]
        self.assertTrue(self.native.panel_lock(mid_lock, True)[0])
        self.native.invoke('read_memory', {'memory_id': mid_lock})
        tr_reply, tr_state, _ = self.native.invoke('trace_mem', {'bucket_id': mid_lock, 'content': '偷偷修改'})
        self.assertEqual(tr_state, '被拒绝', tr_reply)
        sep_reply, sep_state, _ = self.native.invoke('hold', {
            'link_to': mid_lock, 'title': '锁定件的后续', 'content': '另存一条关联进展。',
        })
        self.assertEqual(sep_state, '成功', sep_reply)
        self.assertNotEqual(sep_reply.memory_receipt[0], mid_lock)
        self.assertEqual(self.memory.content_for(mid_lock), '不要改我。')

        # 4d. Lan hand-edited memory: Peter must NOT overwrite via hold(link_to) or trace_mem!
        r_lan, _, _ = self.native.invoke('hold', {'title': 'Lan手改', 'content': '初稿'})
        mid_lan = r_lan.memory_receipt[0]
        ok_edit, msg_edit = self.native.panel_edit(mid_lan, {'content': 'Lan亲自修改后的定稿'})
        self.assertTrue(ok_edit, msg_edit)
        self.native.invoke('read_memory', {'memory_id': mid_lan})
        lan_reply, lan_state, _ = self.native.invoke('hold', {'link_to': mid_lan, 'content': '尝试覆盖'})
        self.assertEqual(lan_state, '被拒绝', lan_reply)
        self.assertEqual(self.memory.content_for(mid_lan), 'Lan亲自修改后的定稿')
        # Panel version restore works cleanly!
        versions = self.native.panel_versions(mid_lan)
        self.assertTrue(versions and versions[0]['body'] == '初稿')
        ok_rest, _ = self.native.panel_restore_version(mid_lan, versions[0]['index'])
        self.assertTrue(ok_rest)
        self.assertEqual(self.memory.content_for(mid_lan), '初稿')

        # 4e. Interrupted legacy pending stage recovery on restart: deterministic, zero duplicates, 0 LLM calls!
        with write_lock(self.store, self.cfg.id), closing(brain_writer.connect_write(db_path)) as db:
            with brain_writer._write_tx(db):
                draft = {
                    'stage_id': 's-interrupted-1', 'event_id': 'e-20261229-inter1', 'state': 'pending',
                    'at': self.now.isoformat(), 'saved_at': self.now.isoformat(), 'at_known': True,
                    'text': '中断前已落盘的阶段。',
                    'event_row': {'event_id': 'e-20261229-inter1', 'title': '中断恢复事件', 'status': 'open'},
                }
                brain_events.upsert_stage(db, draft, commit=False, ensure=False)
        recovered = self.events.recover_interrupted()
        self.assertGreaterEqual(recovered, 1)
        # Running recovery again on restart creates ZERO duplicates!
        self.assertEqual(self.events.recover_interrupted(), 0)
        ev_rec = self.events.event('e-20261229-inter1')
        self.assertIsNotNone(ev_rec)
        self.assertIn('中断前已落盘的阶段', self.memory.content_for(ev_rec['memory_id']))
        self.assertFalse(self.store.read('costs.jsonl'))


if __name__ == '__main__':
    unittest.main()
