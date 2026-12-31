"""Stage 1 EventMemory and NativeMemoryTools regressions (single authoritative body, zero event LLM)."""
import json
import os
import re
import shutil
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_memory_363 import memory_character
from test_native_memory import fixture_event_append, fixture_event_read

from veil.brain.brain_growth import memory_changes
from veil.brain.event_memory import facts
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import MemoryToolResult, NativeMemoryTools
from veil.brain.storage import brain_events, brain_writer
from veil.brain.storage.brain_authority import ProjectionLocked
from veil.brain.storage.brain_events import (
    belief_history,
    ordered_stages,
    stage_summary,
)
from veil.brain.storage.brain_read import read_dream_memories
from veil.brain.storage.brain_writer import save_sidecar
from veil.core.veil_agent import Budget, Chat, Store
from veil.tools.tools_agent import FilesystemTools, mount_tools


class EventFixture(unittest.TestCase):
    def setUp(self):
        base = os.environ.get('VEIL_TEST_TMP')
        self.temp = Path(base) / uuid.uuid4().hex if base else Path(tempfile.mkdtemp())
        self.temp.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.store = Store(self.temp / 'data')
        self.base_store = self.store
        self.budget = Budget(self.store)

    def open_memory(self, budget):
        memory = Memory(self.cfg, self.base_store, budget)
        memory.embedder = lambda: None
        self.addCleanup(memory.__exit__, None, None, None)
        self.memory, self.store = memory, memory.store
        self.native = self.open_tools()

    def rows(self):
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
            return {key: {'content': body} for key, body in db.execute(
                'SELECT id,body FROM memories WHERE is_deleted=0')}

    def open_tools(self):
        return NativeMemoryTools(self.memory, 8192)

    @property
    def events(self):
        return self.native.events

    def save(self, text, title='An experience', **extra):
        args = {'content': text, 'title': title, **extra}
        return self.native.invoke('hold', args)

    def save_sidecar(self, row):
        with closing(brain_writer.connect_write(self.memory.brain_authority.db_path)) as db:
            save_sidecar(db, row)


class EventMemoryTests(EventFixture):
    def setUp(self):
        super().setUp()
        cfg = memory_character()
        self.cfg = replace(cfg, memory={**cfg.memory, 'events': {'enabled': True}},
                           tools={**cfg.tools, 'max_result_bytes': 200})
        self.open_memory(self.budget)
        files = FilesystemTools(self.temp, self.cfg, self.store)
        self.tools = mount_tools(files, self.native)

    def test_rewrite_failure_then_retry_and_reopen(self):
        saved, state, _ = self.save('Lan likes jasmine milk tea.', title='Tea')
        self.assertEqual(state, '成功', saved)
        key = saved.memory_receipt[0]
        args = {'bucket_id': key, 'content': 'Lan used to like jasmine milk tea. Now she prefers unsweetened oolong.'}
        path = self.memory.brain_authority.db_path
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TRIGGER block_revision BEFORE UPDATE OF body ON memories "
                       "BEGIN SELECT RAISE(ABORT,'private detail'); END")
            reply, state, _ = self.native.invoke('trace_mem', args)
            self.assertEqual(state, '出错', reply)
            self.assertIn('nothing was written', reply)
            self.assertNotIn('private detail', reply)
            db.execute('DROP TRIGGER block_revision')
        row = self.store.read_incremental(self.memory.diagnostics)[-1]
        self.assertEqual((row['tool'], row['error_type']), ('trace_mem', 'IntegrityError'))
        self.assertTrue(row['location'].startswith('veil.'))
        self.assertNotIn('private detail', str(row))
        self.assertNotIn('oolong', str(row))
        read = {'memory_id': key}
        old, state, _ = self.native.invoke('read_memory', read)
        self.assertEqual(state, '成功', old)
        self.assertIn('Lan likes jasmine milk tea.', old)
        self.assertNotIn('oolong', old)
        reply, state, _ = self.native.invoke('trace_mem', args)
        self.assertEqual(state, '成功', reply)
        self.open_memory(self.budget)
        self.assertIn(args['content'], self.native.invoke('read_memory', read)[0])

    def test_rejected_message_is_not_event_evidence(self):
        stamp = datetime.now().astimezone().isoformat()
        rows = [
            {'role': 'user', 'message_id': 'visible', 'content': 'delivered text', 'time': stamp},
            {'role': 'user', 'message_id': 'hidden', 'content': 'rejected text', 'time': stamp, 'delivery_rejected': 'blocked'},
        ]
        rows.append(dict(rows[1], role='assistant', message_id='outgoing', autonomy_run_id=stamp))
        for row in rows:
            self.store.append(f'{self.cfg.id}/chat.jsonl', row)
        for source in ({}, {'message_ids': ['visible', 'hidden', 'outgoing']}):
            ev = self.events.record('Noted delivered conversation.', 'Note', at=stamp, source=source)
            detail = self.events.detail(ev['event_id'])
            evidence = [r for st in detail['stages'] for r in st['evidence']]
            self.assertIn('delivered text', str(evidence))
            self.assertNotIn('rejected text', str(evidence))

    def test_chat_follows_timeline_evidence_to_the_complete_original(self):
        self.cfg.tools.update(max_result_bytes=8192, max_steps=6, tool_groups=['memory_admin'])
        tail = 'The spare key is in the blue envelope, not the tin.'
        message = 'A long update about the observatory. ' * 16 + tail
        path = f'{self.cfg.id}/chat.jsonl'
        self.base_store.append(path, {'role': 'user', 'message_id': 'observatory-original',
                                      'content': message, 'time': datetime.now().astimezone().isoformat()})
        self.assertEqual('成功', self.save('We talked about the observatory.', 'The observatory',
                                           sources=['chat:observatory-original'])[1])
        self.cfg.history_rounds = 4
        for i in range(10):
            self.base_store.append(path, {'role': 'user', 'message_id': f'other-{i}', 'content': 'Bread again?'})
            self.base_store.append(path, {'role': 'assistant', 'message_id': f'answer-{i}', 'content': 'Toast.'})

        called = []

        def model(messages, **kwargs):
            offered = {t['function']['name'] for t in kwargs.get('tools') or []}
            results = [m['content'] for m in messages if m['role'] == 'tool']
            if not results:
                self.assertFalse(any(tail in m['content'] for m in messages if isinstance(m.get('content'), str)))
                name, args = 'recall', {'query': 'observatory'}
            elif len(results) == 1:
                self.assertNotIn('memory_timeline', offered)
                self.assertIn('memory_admin', results[-1])
                name, args = 'expand_capability', {'groups': ['memory_admin']}
            elif len(results) == 2:
                event_id = re.search(r'event_id: ([\w-]+)', results[0]).group(1)
                name, args = 'memory_timeline', {'event_id': event_id}
            elif len(results) == 3:
                self.assertNotIn(tail, results[-1])
                ref = re.search(r'evidence \(chat; outer sender: user[^\n]*\[(chat:[^\]]+)\]', results[-1]).group(1)
                name, args = 'dig_back', {'message_id': ref}
            else:
                self.assertIn(message, results[-1])
                return SimpleNamespace(content=tail, tool_calls=[]), 120, 20, 0, 'stop'
            self.assertIn(name, offered)
            called.append(name)
            call = {'id': f'evidence-step-{len(called)}', 'type': 'function',
                    'function': {'name': name, 'arguments': json.dumps(args)}}
            return SimpleNamespace(content=None, tool_calls=[SimpleNamespace(
                id=call['id'], function=SimpleNamespace(**call['function']))],
                model_dump=lambda **_: {'role': 'assistant', 'content': None, 'tool_calls': [call]}), 120, 20, 0, 'stop'

        chat = Chat(self.cfg, self.base_store, self.budget, model, memory=self.memory, output=[].append)
        self.addCleanup(chat.stop_memory_background_tasks)
        chat.tools = self.tools
        chat.opening_pending = False
        chat.send('Where exactly did I say the observatory spare key was?')
        self.assertEqual(['recall', 'expand_capability', 'memory_timeline', 'dig_back'], called)
        self.assertIn(tail, [row['content'] for row in self.base_store.read(path) if row['role'] == 'assistant'])
        eid, = self.events.events()
        self.base_store.update_record(path, 0, {'content': 'Changed plans.'})
        timeline = self.native.invoke('memory_timeline', {'event_id': eid})[0]
        self.assertIn('We talked about the observatory.', timeline)
        self.assertNotIn('observatory-original', timeline)
        self.assertNotIn('A long update', timeline)

    def test_trace_edits_single_body_and_restore_recovers_original_title_and_body(self):
        self.save('First sentence.', 'Original title')
        event = next(iter(self.events.events().values()))
        memory_id = event['memory_id']
        self.native._search({'query': 'First sentence'})
        result, state, _ = self.native.invoke('hold', {'content': 'Second sentence.', 'link_to': memory_id})
        self.assertEqual(state, '成功', result)
        visible = self.memory.content_for(memory_id)
        self.assertIn('First sentence.', visible)
        self.assertIn('Second sentence.', visible)
        self.assertIn(visible, json.loads(self.native.invoke('read_memory', {'memory_id': memory_id})[0])['text'])

        result, state, _ = self.native.invoke('trace_mem', {
            'bucket_id': memory_id, 'old_str': 'Second sentence.', 'new_str': 'Corrected sentence.'})
        self.assertEqual(state, '成功', result)
        old_version = self.native.panel_versions(memory_id)[0]
        self.assertEqual((old_version['title'], old_version['body']), ('Original title', visible))

        result, state, _ = self.native.invoke('trace_mem', {
            'bucket_id': memory_id, 'content': 'Corrected again.', 'title': 'New title'})
        self.assertEqual(state, '成功', result)
        self.assertEqual(self.memory.content_for(memory_id), 'Corrected again.')
        self.assertEqual(self.events.detail(event['event_id'])['story'], 'Corrected again.')
        self.assertEqual(self.events.detail(event['event_id'])['title'], 'New title')

        chosen = next(row for row in self.native.panel_versions(memory_id) if row['body'] == visible)
        self.assertTrue(self.native.panel_restore_version(memory_id, chosen['index'])[0])
        self.assertEqual(self.memory.title_for(memory_id), 'Original title')
        self.assertEqual(self.memory.content_for(memory_id), visible)
        self.assertEqual(self.events.detail(event['event_id'])['story'], visible)

    def test_consecutive_trace_edits_keep_paragraphs_intact(self):
        story = 'Greenhouse day one.\n\n' + 'Many plants. ' * 20 + 'Seeds.' + '\n\nBluebell day two.'
        self.save(story, title='Bluebell')
        result = self.native.invoke('recall', {'query': 'Bluebell'})[0]
        mid = re.search(r'Memory ID: (\S+)', result)[1]
        for old, new in (('one', 'Monday'), ('two', 'Tuesday')):
            reply, state, _ = self.native.invoke('trace_mem', {'bucket_id': mid, 'old_str': old, 'new_str': new})
            self.assertEqual(state, '成功', reply)
        self.assertEqual(self.memory.content_for(mid), story.replace('one', 'Monday').replace('two', 'Tuesday'))

    def test_title_and_reason_survive_a_targeted_rewrite(self):
        saved = self.events.record('Lantern at dawn.', 'Lantern', why='Old reason')
        mid = saved['memory_id']
        self.native._search({'query': 'Lantern'})
        self.assertEqual(self.native.invoke('trace_mem', {'bucket_id': mid, 'title': 'Sunrise'})[1], '成功')
        self.assertEqual(self.events.detail(saved['event_id'])['title'], 'Sunrise')
        result, state, _ = self.native.invoke('trace_mem', {'bucket_id': mid, 'content': 'Another dawn.', 'why_remembered': 'New reason'})
        self.assertEqual(state, '成功', result)
        row = self.memory._brain_read(lambda r: r.memory(mid))
        self.assertEqual((row['title'], row['why_remembered']), ('Sunrise', 'New reason'))

    def test_event_rewrite_rechecks_the_revision_after_the_tool_read(self):
        saved = self.events.record('A lantern at dawn.', 'Lantern', why='Old reason')
        mid = saved['memory_id']
        self.assertEqual(self.native.invoke('read_memory', {'memory_id': mid})[1], '成功')
        before = self.memory._brain_read(lambda reader: reader.memory(mid))
        original_call = self.memory.brain_authority.call
        raced = []

        def racing_call(name, call_args, **kw):
            if name == 'trace_mem' and not raced:
                raced.append(True)
                reply, status, _ = self.native.invoke('trace_mem', {'bucket_id': mid, 'why_remembered': 'Newer reason'})
                self.assertEqual(status, '成功', reply)
            return original_call(name, call_args, **kw)

        with patch.object(self.memory.brain_authority, 'call', side_effect=racing_call):
            reply, status, _ = self.native.invoke('trace_mem', {'bucket_id': mid,
                'content': 'Stale body', 'title': 'Stale title'})
        self.assertEqual(raced, [True])
        self.assertNotEqual(status, '成功', reply)
        row = self.memory._brain_read(lambda reader: reader.memory(mid))
        self.assertEqual((row['body'], row['title'], row['why_remembered']),
                         (before['body'], before['title'], 'Newer reason'))

    def test_reason_only_panel_edit_wins_even_during_embedding(self):
        saved = self.events.record('Lantern at dawn.', 'Lantern', why='Old reason')
        mid = saved['memory_id']
        self.native._search({'query': 'Lantern'})
        edits = []

        def edit(_):
            edits.append(self.native.panel_edit(mid, {'why_remembered': 'My own reason.'})[0])

        with patch.object(self.memory, 'embedder', return_value=edit):
            result = self.native.invoke('trace_mem', {'bucket_id': mid, 'content': 'Another dawn.', 'why_remembered': 'Stale reason.'})
        self.assertEqual(edits, [True])
        self.assertNotEqual(result[1], '成功', result)
        self.assertEqual(self.native.invoke('trace_mem', {'bucket_id': mid, 'why_remembered': 'Stale reason.'})[1], '被拒绝')
        row = self.memory._brain_read(lambda reader: reader.memory(mid))
        self.assertEqual((row['body'], row['why_remembered']), ('Lantern at dawn.', 'My own reason.'))

    def test_native_timeline_and_trace_receipts_reach_the_follow_up_request(self):
        from test_p23_tool_facts_and_capture import (
            P23ToolFactsAndCaptureTests as fixture,
        )

        first = self.events.record('The charcoal note arrived before dawn.', 'The charcoal note')
        self.events.record('The charcoal note got a new drawing at noon.', 'The charcoal note',
                           event_id=first['event_id'])
        event_id, memory_id = first['event_id'], first['memory_id']
        model = Mock(side_effect=[
            (fixture.message([fixture.tool_call('memory_timeline', json.dumps({'event_id': event_id}), 'timeline')]), 50, 10, 0),
            (fixture.message([fixture.tool_call('trace_mem', json.dumps({
                'bucket_id': memory_id, 'content': 'The charcoal note got a drawing.',
                'edit_reason': 'Shorten the story'}), 'trace_mem')]), 50, 10, 0),
            (fixture.message(content='I combined the stages.'), 50, 10, 0),
            (fixture.message(content='The stages still exist.'), 50, 10, 0),
        ])
        chat = Chat(self.cfg, self.store, self.budget, model, memory=self.memory,
                    tools=self.tools, memory_tools=self.native, output=lambda _: None)
        chat.send('Check and shorten the story.')
        chat.send('Did that remove the extra stage?')
        self.assertEqual(len(self.events.stages(event_id)), 2)
        self.assertEqual(model.call_count, 4)
        messages = model.call_args.args[0]
        recent = '\n'.join(str(m.get('content')) for m in messages if m.get('role') == 'system')
        self.assertIn(f'event_id={event_id} | result: 2 timeline stages at the time of the read', recent)
        self.assertIn(f'memory_id={memory_id} | result: memory body edited; previous version kept; '
                      'no timeline stages merged', recent)
        receipts = recent.split('Recent tool calls from tools.jsonl', 1)[1].split('Memories recalled', 1)[0]
        self.assertNotIn('The charcoal note got a drawing.', receipts)
        self.assertNotIn('Shorten the story', receipts)

    def test_trace_does_not_claim_it_edited_unchanged_body(self):
        _, state, _ = self.save('The charcoal note arrived before dawn.', 'The charcoal note')
        self.assertEqual(state, '成功')
        memory_id, row = next(iter(self.rows().items()))
        self.assertEqual(self.native.invoke('read_memory', {'memory_id': memory_id})[1], '成功')
        for extra in ({}, {'title': 'A renamed note'}):
            with self.subTest(extra=extra):
                result, state, _ = self.native.invoke('trace_mem', {
                    'bucket_id': memory_id, 'content': row['content'], **extra,
                })
                self.assertEqual(state, '成功', result)
                self.assertNotIsInstance(result, MemoryToolResult)

    def test_identical_body_and_new_title_keep_a_finished_event_closed(self):
        saved = self.events.record('A lantern at dawn.', 'Lantern')
        eid, mid = saved['event_id'], saved['memory_id']
        self.assertEqual(self.events.close_event(eid, why='finished for now'), 'closed')
        self.native.invoke('read_memory', {'memory_id': mid})
        content = self.memory.content_for(mid)
        result, state, _ = self.native.invoke('trace_mem', {
            'bucket_id': mid, 'content': content, 'title': 'Renamed lantern'})
        self.assertEqual(state, '成功', result)
        event = self.events.events()[eid]
        self.assertEqual((event['status'], event['closed_reason'], event['title']),
                         ('closed', 'finished', 'Renamed lantern'))
        self.native.invoke('read_memory', {'memory_id': mid})
        self.assertEqual(self.native.invoke('trace_mem', {'bucket_id': mid, 'content': 'Another dawn.'})[1], '成功')
        self.assertEqual(self.events.events()[eid]['status'], 'open')

    def test_record_reopens_finished_event_but_not_a_merged_event(self):
        first = self.events.record('lit the small lantern', 'Lantern', at='2026-01-01')
        eid = first['event_id']
        self.assertEqual(self.events.close_event(eid, why='finished for now'), 'closed')
        self.assertEqual(self.events.events()[eid]['closed_reason'], 'finished')
        reopened = self.events.record('lit the lantern again', 'Lantern', event_id=eid, at='2026-01-02')
        self.assertEqual(reopened['memory_id'], first['memory_id'])
        self.assertEqual(self.events.events()[eid]['status'], 'open')
        fixture_event_append(self.events.memory, 'events', {**self.events.events()[eid], 'status': 'merged'})
        with self.assertRaisesRegex(ValueError, 'unknown event'):
            self.events.record('not another stage', 'Lantern', event_id=eid, source_key='new')
        self.assertEqual(len(self.events.stages(eid)), 2)

    def test_growth_and_overview_follow_each_edit_instead_of_repeating_the_latest_body(self):
        saved = self.events.record('Stage one body.', 'Growth check')
        mid = saved['memory_id']
        self.native.invoke('read_memory', {'memory_id': mid})
        self.native.invoke('trace_mem', {'bucket_id': mid, 'content': 'Stage two edited body.'})
        self.native.invoke('trace_mem', {'bucket_id': mid, 'content': 'Stage three edited body.'})
        changes = memory_changes(self.memory.brain_authority.db_path, '2000-01-01', '2099-12-31')
        self.assertTrue(changes)

    def test_stage_bounds_are_instants_not_local_clock_strings(self):
        stages = [
            {'stage_id': 's1', 'at': '2026-05-01T20:00:00+08:00', 'text': 'east'},
            {'stage_id': 's2', 'at': '2026-05-01T10:00:00-04:00', 'text': 'west'},
        ]
        summary = stage_summary(stages)
        self.assertEqual((summary['first_at'], summary['last_at']),
                         ('2026-05-01T20:00:00+08:00', '2026-05-01T10:00:00-04:00'))
        self.assertEqual([s['stage_id'] for s in ordered_stages(stages)], ['s1', 's2'])
        self.assertEqual(belief_history([{'stage_id': 's1', 'at': '2026-05-01', 'interpretation': 'A'},
                                         {'stage_id': 's2', 'at': '2026-05-02', 'interpretation': 'B'}])[0]['invalid_at'],
                         '2026-05-02')

    def test_archived_event_cannot_be_read_through_the_timeline(self):
        saved = self.events.record('A quiet pier.', 'Pier')
        self.assertTrue(self.native.panel_archive(saved['memory_id'])[0])
        _, state, _ = self.native.invoke('memory_timeline', {'event_id': saved['event_id']})
        self.assertEqual(state, '被拒绝')

    def test_timeline_pages_every_stage_and_shows_evidence(self):
        self.cfg.tools['max_result_bytes'] = 8192
        self.base_store.append(f'{self.cfg.id}/chat.jsonl', {
            'role': 'user', 'message_id': 'ev-msg-1', 'content': 'Pier lantern lit.',
            'time': '2026-11-20T10:00:00+08:00',
        })
        first = self.events.record('Stage 0.', 'Paged', at='2026-11-20T10:01:00+08:00',
                                   source={'kind': 'chat', 'message_ids': ['ev-msg-1']})
        for i in range(1, 5):
            self.events.record(f'Stage {i}.', 'Paged', event_id=first['event_id'],
                               at=f'2026-11-2{i}T10:00:00+08:00')
        page1, next_offset, total = self.events.timeline(first['event_id'], offset=0, limit=2)
        self.assertEqual(total, 5)
        self.assertEqual(next_offset, 2)
        self.assertIn('Stage 0.', page1)
        self.assertIn('[chat:ev-msg-1]', page1)
        page2, next2, _ = self.events.timeline(first['event_id'], offset=next_offset, limit=3)
        self.assertIsNone(next2)
        self.assertIn('Stage 4.', page2)

    def test_same_save_retried_with_same_stage_id_is_idempotent(self):
        first = self.events.record('Bought blue notebook.', 'Notebook',
                                   at='2026-11-20T10:00:00+08:00', source_key='st-idem-1')
        again = self.events.record('Bought blue notebook.', 'Notebook',
                                   at='2026-11-20T10:05:00+08:00', source_key='st-idem-1')
        self.assertTrue(again['duplicate'])
        self.assertEqual(again['event_id'], first['event_id'])
        self.assertEqual(len(self.events.stages(first['event_id'])), 1)

    def test_target_rewrites_body_but_link_appends_stage_with_interpretation(self):
        first = self.events.record('First impression.', 'Walk', at='2026-11-20T10:00:00+08:00',
                                   interpretation='Thought it would rain.')
        mid, eid = first['memory_id'], first['event_id']
        self.native.invoke('read_memory', {'memory_id': mid})
        res, state, _ = self.native.invoke('hold', {
            'link_to': mid, 'content': 'The sky cleared up.', 'interpretation': 'Clear afternoon.'})
        self.assertEqual(state, '成功', res)
        self.assertEqual(len(self.events.stages(eid)), 2)
        self.assertIn('The sky cleared up.', self.memory.content_for(mid))
        res2, state2, _ = self.native.invoke('trace_mem', {'bucket_id': mid, 'content': 'Rewritten clean summary.'})
        self.assertEqual(state2, '成功', res2)
        self.assertEqual(self.memory.content_for(mid), 'Rewritten clean summary.')
        self.assertEqual(len(self.events.stages(eid)), 2)

    def test_event_facts_do_not_treat_version_components_as_counts(self):
        extracted = facts('Upgraded to v1.2.3 on 2026-11-20 with 4 lanterns in notes.md')
        self.assertIn('2026-11-20', extracted['dates'])
        self.assertNotIn('2', extracted['numbers'])
        self.assertNotIn('3', extracted['numbers'])

    def test_full_chain_three_saves_revise_lan_split_move_restart(self):
        self.open_memory(self.budget)
        eid = None
        for when, text, reading in [
            ('2026-11-20T03:42:00+08:00', 'She was angry about the file list and the charcoal note.',
             'I thought she just needed space.'),
            ('2026-11-20T17:08:00+08:00', 'Later the charcoal note had one word: meh.',
             'I learned the silence was anger, not space.'),
            ('2026-11-21T09:00:00+08:00', 'The next morning the charcoal note was still on the desk.',
             'I decided not to ask about the meh.'),
        ]:
            saved = self.events.record(text, 'The charcoal note', at=when,
                                       interpretation=reading, event_id=eid)
            eid = saved['event_id']
        event_id = eid
        key = self.events.events()[event_id]['memory_id']
        self.assertEqual(len(self.events.stages(event_id)), 3)
        self.assertEqual(len(self.events.event_map(self.rows())), 1)

        # Direct revision updates body without adding a stage.
        self.assertEqual(self.native.invoke('read_memory', {'memory_id': key})[1], '成功')
        self.assertEqual(self.native.invoke('trace_mem', {'bucket_id': key,
            'content': '整理后的完整故事：争执、meh、第二天那张纸。'})[1], '成功')
        self.assertEqual(len(self.events.stages(event_id)), 3)

        # Restart preserves single-body revision and stages.
        self.open_memory(self.budget)
        self.assertEqual(self.memory.content_for(key), '整理后的完整故事：争执、meh、第二天那张纸。')
        self.assertEqual(self.events.detail(event_id)['story'], '整理后的完整故事：争执、meh、第二天那张纸。')
        self.assertTrue(self.events.detail(event_id)['versions'])
        self.assertEqual(len(self.events.stages(event_id)), 3)

        # A free rewrite cannot be separated by reconstructing obsolete stages.
        stages = self.events.stages(event_id)
        self.assertIsNone(self.events.split_event(event_id, [stages[-1]['stage_id']]))
        self.assertEqual(self.memory.content_for(key), '整理后的完整故事：争执、meh、第二天那张纸。')
        revised = '\n\n'.join([stages[0]['text'], 'Corrected middle paragraph.', stages[-1]['text']])
        self.assertEqual(self.native.invoke('read_memory', {'memory_id': key})[1], '成功')
        self.assertEqual(self.native.invoke('trace_mem', {'bucket_id': key, 'content': revised})[1], '成功')
        new_id = self.events.split_event(event_id, [stages[-1]['stage_id']], 'The next morning')
        self.assertIsNotNone(new_id)
        self.assertEqual(len(self.events.stages(event_id)), 2)
        self.assertEqual(len(self.events.stages(new_id)), 1)
        self.assertTrue(self.events.move_stage(stages[0]['stage_id'], new_id))
        self.assertEqual(len(self.events.stages(new_id)), 2)
        self.assertEqual(len(self.events.stages(event_id)), 1)
        self.assertEqual(self.memory.content_for(key), 'Corrected middle paragraph.')
        self.assertTrue(fixture_event_read(self.memory, 'event-op'))
        self.assertEqual(len(self.events.event_map(self.rows())), 2)

        # Lan's manual edit protects against later automatic append.
        self.save_sidecar({'kind': 'lan_edit', 'memory_id': key, 'time': '2099-01-01T00:00:00+00:00'})
        before = self.memory.content_for(key)
        with self.assertRaises(ProjectionLocked):
            self.events.record('A fourth note arrives after Lan fixed the story.', 'The charcoal note',
                               at='2026-11-21T12:00:00+08:00', event_id=event_id)
        self.assertEqual(self.memory.content_for(key), before)

        # Restart keeps both memories intact.
        self.open_memory(self.budget)
        self.assertEqual(len(self.events.event_map(self.rows())), 2)
        self.assertTrue(self.native.events.detail(new_id)['story'])

    def test_recall_directory_batch_can_exceed_sqlite_placeholder_limit(self):
        event = self.events.record('A single lantern.', 'Lantern')
        key = event['memory_id']

        def read(reader):
            limit = reader.connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
            return reader.memories([key, *(f'other-{i}' for i in range(limit))], visibility_only=True)

        self.assertIn(key, self.memory._brain_read(read, on_error=self.fail) or {})

    def test_split_keeps_the_stage_reason_original_and_dates_through_source_deletion(self):
        from veil.server.http_routes import ApiRoutes

        events, dbpath = self.events, self.memory.brain_authority.db_path
        first, second = '2026-05-01T15:20:00+08:00', '2026-05-07T22:00:00+08:00'
        old = events.record('I found a cracked blue tile.', 'Tile', why='I was curious.', at=first)
        self.base_store.append('fake/chat.jsonl', {'message_id': 'blue-ring', 'role': 'user',
                               'content': 'The glazes turn blue after firing.', 'time': second})
        note = 'I was surprised by the color change.'
        events.record('It fired blue after all.', 'Tile', event_id=old['event_id'], at=second,
                      why=note, source={'message_ids': ['blue-ring']})
        sid = events.stages(old['event_id'])[-1]['stage_id']
        with closing(brain_writer.connect_write(dbpath)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            raw = db.execute("SELECT payload_json FROM event_ledger WHERE stage_id=? LIMIT 1", (sid,)).fetchone()
            self.assertNotIn('stage_id', json.loads(raw[0]))
            db.execute('UPDATE event_ledger SET event_id=?,memory_id=? WHERE stage_id=?',
                       (old['event_id'], old['memory_id'], sid))
            brain_events.append_ledger(db, 'stage-evidence', {
                'stage_id': 'gone-from-old-import', 'event_id': old['event_id'],
                'memory_id': old['memory_id'], 'kind': 'chat', 'text': 'private orphan'})
            brain_writer.apply_digest(db)
        new = events.split_event(old['event_id'], [sid], 'Firing')
        moved = events.detail(new)
        self.assertEqual((first, first), tuple(events.detail(old['event_id'])[k] for k in ('first_at', 'last_at')))
        self.assertEqual((second, second), tuple(moved[k] for k in ('first_at', 'last_at')))
        rendered, state, _ = self.native.invoke('read_memory', {'memory_id': moved['memory_id']})
        self.assertEqual(state, '成功')
        self.assertIn(note, rendered)
        self.assertIn(note, events.timeline(new)[0])
        self.assertEqual(events.timeline(new)[0].count('[chat:blue-ring]'), 1)
        handler = SimpleNamespace(hub=SimpleNamespace(memory_tools=self.native))
        response = ApiRoutes._get_memory_event(handler, {'id': [new]})
        code, detail = response.status_code, json.loads(response.body)
        self.assertEqual((code, detail['linked_memories'][0]['memory_id']), (200, moved['memory_id']))
        self.assertNotIn('chat:blue-ring', read_dream_memories(dbpath, old['memory_id'])[0]['chat_refs'])
        with closing(brain_writer.connect_write(dbpath)) as db:
            brain_writer.hard_delete(db, old['memory_id'])
            self.assertFalse(db.execute("SELECT 1 FROM event_ledger WHERE stage_id='gone-from-old-import'").fetchone())
        dream = read_dream_memories(dbpath, moved['memory_id'])[0]
        self.assertEqual(dream['why_remembered'], note)
        self.assertIn('chat:blue-ring', dream['chat_refs'])
        self.assertTrue(any(x['message_id'] == 'blue-ring' for x in events.detail(new)['stages'][0]['evidence']))
        with closing(brain_writer.connect_write(dbpath)) as db:
            brain_writer.hard_delete(db, moved['memory_id'])
            self.assertFalse(db.execute("SELECT 1 FROM event_ledger WHERE stage_id=?", (sid,)).fetchone())

    def test_a_stage_can_be_split_again_after_moving_it_back(self):
        event_id = self.events.record('The first lantern went out.', 'Lantern walk')['event_id']
        self.events.record('We found another in the shed.', 'Lantern walk', event_id=event_id)
        stage_id = self.events.stages(event_id)[-1]['stage_id']
        first = self.events.split_event(event_id, [stage_id], 'The shed')
        self.assertTrue(self.events.move_stage(stage_id, event_id))
        second = self.events.split_event(event_id, [stage_id], 'The shed again')
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)
        self.assertEqual('emptied', self.events.events()[first]['closed_reason'])
        self.assertEqual([stage_id], [row['stage_id'] for row in self.events.stages(second)])

    def test_close_event_respects_lock_acquired_after_precheck(self):
        saved = self.events.record('We heard a bell by the pier.', 'The bell')
        authority = self.memory.brain_authority
        write = authority.write_event_rows

        def lock_then_write(*args, **kwargs):
            self.native.sidecar.set_locked(saved['memory_id'], True)
            return write(*args, **kwargs)

        with patch.object(authority, 'write_event_rows', side_effect=lock_then_write):
            self.assertEqual('locked', self.events.close_event(saved['event_id']))
        self.assertEqual('open', self.events.events()[saved['event_id']]['status'])

    def test_events_off_keeps_the_old_save_path(self):
        cfg = replace(self.cfg, memory={k: v for k, v in self.cfg.memory.items() if k != 'events'})
        memory = Memory(cfg, self.base_store, self.budget)
        memory.embedder = lambda: None
        self.addCleanup(memory.__exit__, None, None, None)
        native = NativeMemoryTools(memory, 8192)
        self.assertIsNone(native.events)
        self.assertNotIn('memory_timeline', [tool.name for tool in native.tools])
        native.invoke('hold', {'content': 'A standalone fictional memory.', 'title': 'Standalone'})
        self.assertEqual(len(fixture_event_read(memory, 'events')), 0)

    def test_split_only_moves_committed_stages_and_rolls_back_as_one_change(self):
        first = self.events.record('The lantern started glowing.', 'Lantern')
        event_id = first['event_id']
        second = self.events.record('The lantern warmed my hand.', 'Lantern', event_id=event_id)
        fixture_event_append(self.events.memory, 'event-stages', {
            'stage_id': 'st-unfinished', 'event_id': event_id, 'state': 'pending',
            'at': '2026-11-22T10:00:00+08:00', 'text': 'Unfinished stage.',
        })
        self.assertIsNone(self.events.split_event(event_id, [first['stage_id'], 'st-unfinished']))
        self.assertIsNone(self.events.split_event(event_id, [first['stage_id'], second['stage_id']]))
        with patch.object(brain_events, 'append_ledger', side_effect=OSError('audit write interrupted')):
            with self.assertRaisesRegex(OSError, 'audit write interrupted'):
                self.events.split_event(event_id, [second['stage_id']])
        self.assertEqual(set(self.events.events()), {event_id})
        self.assertEqual({row['stage_id'] for row in self.events.stages(event_id)},
                         {first['stage_id'], second['stage_id']})
        self.assertEqual([row['stage_id'] for row in self.events.pending_stages()], ['st-unfinished'])

    def test_move_last_stage_archives_atomically_and_rolls_back_on_archive_failure(self):
        first = self.events.record('First part of the lantern walk.', 'Lantern walk')
        event_id, old_key = first['event_id'], first['memory_id']
        self.events.record('Second part of the lantern walk.', 'Lantern walk', event_id=event_id)
        stages = self.events.stages(event_id)
        new_id = self.events.split_event(event_id, [stages[0]['stage_id']], 'Lantern start')
        self.assertIsNotNone(new_id)

        for key in (old_key, self.events.events()[new_id]['memory_id']):
            self.native.sidecar.set_locked(key, True)
            self.assertFalse(self.events.move_stage(stages[1]['stage_id'], new_id))
            self.native.sidecar.set_locked(key, False)

        self.save_sidecar({'kind': 'lan_edit', 'memory_id': old_key, 'time': '2099-01-01T00:00:00+00:00'})
        self.assertFalse(self.events.move_stage(stages[1]['stage_id'], new_id))
        self.assertEqual(self.events.stages(event_id)[0]['stage_id'], stages[1]['stage_id'])
        self.save_sidecar({'kind': 'lan_edit', 'memory_id': old_key, 'time': '2000-01-01T00:00:00+00:00'})

        with patch.object(brain_writer, 'apply_set_state', side_effect=RuntimeError('archive boom')):
            with self.assertRaisesRegex(RuntimeError, 'archive boom'):
                self.events.move_stage(stages[1]['stage_id'], new_id)
        self.assertEqual(self.events.events()[event_id]['status'], 'open')
        self.assertEqual(len(self.events.stages(event_id)), 1)
        self.assertTrue(self.memory.refresh_visibility(old_key))

        self.assertTrue(self.events.move_stage(stages[1]['stage_id'], new_id))
        old_event = self.events.events()[event_id]
        self.assertEqual(old_event['status'], 'closed')
        self.assertEqual(old_event['closed_reason'], 'emptied')
        self.assertFalse(self.memory.refresh_visibility(old_key))
        self.assertTrue(self.memory.is_archived(old_key))
        hits = self.memory.search_candidates('lantern walk', 8)
        self.assertNotIn(old_key, [row['id'] for row in hits])

    def test_record_and_continuation_succeed_locally_when_embedder_fails(self):
        self.memory.embedder = Mock(side_effect=RuntimeError('embedding service down'))
        receipt = self.events.record(
            'We tested the rooftop telescope in the rain.', 'Rooftop telescope',
            at='2026-11-22T20:00:00+08:00')
        self.assertFalse(receipt.get('pending', False))
        self.assertTrue(receipt.get('index_pending'))
        memory_id = receipt['memory_id']
        self.assertIn('rooftop telescope', self.memory.content_for(memory_id).lower())
        hits = self.memory.search_candidates('telescope rain', 8)
        self.assertIn(memory_id, [row['id'] for row in hits])

        second = self.events.record(
            'Later the clouds cleared and we saw Jupiter.', 'Rooftop telescope',
            event_id=receipt['event_id'], at='2026-11-22T21:00:00+08:00')
        self.assertFalse(second.get('pending', False))
        self.assertEqual(second['event_id'], receipt['event_id'])
        self.assertIn('Jupiter', self.memory.content_for(memory_id))


if __name__ == '__main__':
    unittest.main()
