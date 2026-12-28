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
from veil.brain.event_memory import EventMemory
from veil.brain.event_story import EventStory, facts
from veil.brain.experience_memory import ExperienceMemory, load_settings
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import MemoryToolResult, NativeMemoryTools
from veil.brain.storage import brain_events, brain_migrate, brain_writer, veil_brain
from veil.brain.storage.brain_authority import ProjectionConflict, ProjectionLocked
from veil.brain.storage.brain_events import (
    belief_history,
    ordered_stages,
    stage_summary,
)
from veil.brain.storage.brain_read import BrainRead, read_dream_memories
from veil.brain.storage.brain_writer import memory_edit_revision, save_sidecar
from veil.core.veil_agent import Budget, Chat, Store
from veil.tools.tools_agent import FilesystemTools, mount_tools


class StubModel:
    """Deterministic stand-in for the grouping model: same words -> first candidate, unrelated -> null."""
    def __call__(self, messages, **kwargs):
        payload = json.loads(messages[-1]['content'])
        if 'stages' in payload:
            parts = [payload['existing_story']] if payload['existing_story'] else []
            parts.extend(stage['text'] for stage in payload['stages'])
            return json.dumps({'story': ' '.join(parts)}), 1, 1, 0, 'stop'
        stage = payload['new_stage']['text'].lower()
        candidates = payload.get('candidates') or []
        if not candidates or any(word in stage for word in ('oslo', 'quantum', 'conference')):
            choice = None
        else:
            choice = candidates[0]['event_id']
            best = 0
            for candidate in candidates:
                score = len(set(stage.split()) & set(str(candidate).lower().split()))
                if score > best:
                    best, choice = score, candidate['event_id']
        return (json.dumps({'event_id': choice, 'confidence': 0.9, 'reason': 'stub'}),
                1, 1, 0, None)


class StoryModel(StubModel):
    """Grouping stays JSON; the story request gets a natural narrative that keeps every stage."""
    def __call__(self, messages, **kwargs):
        payload = json.loads(messages[-1]['content'])
        if 'existing_story' in payload and 'stages' in payload:
            parts = [payload['existing_story']] if payload['existing_story'] else []
            parts.extend(f"{str(stage.get('at'))[:10]} {stage['text']}" for stage in payload['stages'])
            for belief in payload.get('beliefs') or []:
                parts.append(f"At the time I thought {belief['belief']} ({str(belief.get('at'))[:10]}).")
            return (json.dumps({'story': '\n\n'.join(parts)}), 1, 1, 0, None)
        return super().__call__(messages, **kwargs)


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
        memory = Memory(self.cfg, self.base_store, budget, Mock())
        memory.embedder = lambda: None
        self.addCleanup(memory.__exit__, None, None, None)
        self.memory, self.store = memory, memory.store
        self.native = self.open_tools()

    def rows(self):
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
            return {key: {'content': body} for key, body in db.execute(
                'SELECT id,body FROM memories WHERE is_deleted=0')}

    def open_tools(self):
        return NativeMemoryTools(self.memory, 8192, model=self.model)

    @property
    def events(self):
        return self.native.events

    def save(self, text, title='An experience', **extra):
        args = {'content': text, 'title': title, **extra}
        return self.native.invoke('hold', args)


class EventMemoryTests(EventFixture):
    def setUp(self):
        super().setUp()
        cfg = memory_character()
        self.cfg = replace(cfg, memory={**cfg.memory, 'events': {'enabled': True}},
                           tools={**cfg.tools, 'max_result_bytes': 200})
        self.model = StubModel()
        self.open_memory(self.budget)
        files = FilesystemTools(self.temp, self.cfg, self.store)
        self.tools = mount_tools(files, self.native)

    def test_rejected_message_is_not_event_evidence(self):
        stamp = datetime.now().astimezone().isoformat()
        rows = [
            {'role': 'user', 'message_id': 'visible', 'content': 'delivered text', 'time': stamp},
            {'role': 'user', 'message_id': 'hidden', 'content': 'rejected text', 'time': stamp, 'delivery_rejected': 'blocked'},
        ]
        rows.append(dict(rows[1], role='assistant', message_id='outgoing', autonomy_run_id=stamp))
        for row in rows:
            self.store.append(f'{self.cfg.id}/chat.jsonl', row)
        story = EventStory(self.memory, {'evidence_items': 4, 'evidence_chars': 100,
                           'evidence_minutes': 60})
        for source in ({}, {'message_ids': ['visible', 'hidden', 'outgoing']}):
            collected, explicit, evidence = story.stage_evidence({'at': stamp, 'source': source})
            self.assertIn('delivered text', str(evidence))
            self.assertNotIn('rejected text', str((collected, explicit, evidence, story.evidence_preview(stamp, source))))

    def test_stage_and_grouping_use_the_confirmed_delivery_of_a_queued_wake(self):
        stamp = datetime.now().astimezone().isoformat()
        tool = dict(tool='bubble_up', path='bubble_up', state='已暂缓', queued_ids=['bubble'])
        self.store.append(f'{self.cfg.id}/autonomy.jsonl', dict(
            started_at=stamp, finished_at=stamp, note='A blue bird.', result='搁置',
            awaiting_delivery=True, result_reason='尚未确认送达', tools=[tool]))
        self.store.append(f'{self.cfg.id}/tools.jsonl', dict(tool, time=stamp, detail='Queue receipt'))
        self.assertIn('排队消息尚未确认送达', str(self.events.story.evidence_preview(stamp)))
        self.store.append(f'{self.cfg.id}/chat.jsonl', dict(
            time=stamp, role='assistant', message_id='bubble', content='Look!', autonomy_run_id=stamp))
        story = self.events.story
        for evidence in (story.evidence_preview(stamp), story.stage_evidence({'at': stamp})[2]):
            self.assertIn('排队消息已送达', str(evidence))
            self.assertIn('A blue bird.', str(evidence))
            self.assertNotIn('尚未确认送达', str(evidence))
            self.assertNotIn('Queue receipt', str(evidence))

    def test_read_follows_related_story_saved_by_event_memory(self):
        events = EventMemory(self.memory, settings={'enabled': True})
        earlier = events.record('Copper lantern above the entrance', 'Old entrance', at='2026-10-01')
        later = events.record('Lantern exhibition downtown', 'Evening exhibition', at='2026-10-15')
        self.assertNotEqual(earlier['event_id'], later['event_id'])
        row = events.events()[later['event_id']]
        fixture_event_append(events.memory, 'events', {**row, 'related_to': [earlier['event_id']]})
        events.record('Went back for the catalogue', 'Evening exhibition',
                      event_id=later['event_id'], at='2026-10-16')

        text, state, _ = self.native.invoke('read_memory', {'memory_id': later['memory_id']})
        self.assertEqual(state, '成功')
        self.assertEqual(json.loads(text)['related_memories'], [
            {'memory_id': earlier['memory_id'], 'title': 'Old entrance'}])

    def test_chat_follows_timeline_evidence_to_the_complete_original(self):
        self.cfg.tools['max_result_bytes'] = 8192
        tail = 'The spare key is in the blue envelope, not the tin.'
        message = 'A long update about the observatory. ' * 16 + tail
        path = f'{self.cfg.id}/chat.jsonl'
        self.base_store.append(path, {'role': 'user', 'message_id': 'observatory-original',
                                      'content': message, 'time': datetime.now().astimezone().isoformat()})
        self.assertEqual('成功', self.save('We talked about the observatory.', 'The observatory')[1])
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
                event_id = re.search(r'memory_timeline event_id: ([\w-]+)', results[-1]).group(1)
                name, args = 'memory_timeline', {'event_id': event_id}
            elif len(results) == 2:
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
        self.assertEqual(['recall', 'memory_timeline', 'dig_back'], called)
        self.assertIn(tail, [row['content'] for row in self.base_store.read(path) if row['role'] == 'assistant'])
        eid, = self.events.events()
        self.base_store.update_record(path, 0, {'content': 'Changed plans.'})
        timeline = self.native.invoke('memory_timeline', {'event_id': eid})[0]
        self.assertIn('We talked about the observatory.', timeline)
        self.assertNotIn('observatory-original', timeline)
        self.assertNotIn('A long update', timeline)

    def test_trace_uses_visible_spacing_and_restore_recovers_the_original_title(self):
        self.save('First sentence.', 'Original title')
        event = next(iter(self.events.events().values()))
        memory_id = event['memory_id']
        self.native._search({'query': 'First sentence'})
        story = 'First sentence.\nSecond sentence.'
        with patch.object(self.events.story, 'model', return_value=(json.dumps({'story': story}), 1, 1, 0, 'stop')):
            result, state, _ = self.native.invoke('hold', {
                'title': 'Original title', 'content': 'Second sentence.', 'link_to': memory_id})
        self.assertEqual(state, '成功', result)
        self.assertEqual(self.events.detail(event['event_id'])['story'], story)
        visible = self.memory.content_for(memory_id)
        self.assertEqual(visible, 'First sentence. Second sentence.')
        # Continuing a story returns its ID, not the rewritten text.
        self.assertIn(visible, self.native.invoke('read_memory', {'memory_id': memory_id})[0])
        result, state, _ = self.native.invoke('trace_mem', {
            'bucket_id': memory_id, 'old_str': visible, 'new_str': 'Corrected sentence.'})
        self.assertEqual(state, '成功', result)
        old_version = self.native.panel_versions(memory_id)[0]
        self.assertEqual((old_version['title'], old_version['body']), ('Original title', story))
        result, state, _ = self.native.invoke('trace_mem', {
            'bucket_id': memory_id, 'content': 'Corrected again.', 'title': 'New title'})
        self.assertEqual(self.events.detail(event['event_id'])['story'], 'Corrected again.')
        self.assertEqual(self.memory.content_for(memory_id), 'Corrected again.')
        self.assertEqual(state, '成功', result)
        self.assertEqual(self.events.detail(event['event_id'])['title'], 'New title')
        chosen = next(row for row in self.native.panel_versions(memory_id) if row['body'] == story)
        self.assertTrue(self.native.panel_restore_version(memory_id, chosen['index'])[0])
        self.assertEqual(self.memory.title_for(memory_id), 'Original title')
        self.assertEqual(self.events.detail(event['event_id'])['story'], story)
        self.assertEqual(self.memory.content_for(memory_id), visible)

    def test_consecutive_trace_edits_keep_paragraphs_and_the_short_search_view_current(self):
        self.events.settings['summary_chars'] = 120
        story = 'Greenhouse day one.\n\n' + 'Many plants. ' * 20 + 'Seeds.' + '\n\nBluebell day two.'
        self.save(story, title='Bluebell')
        result = self.native.invoke('recall', {'query': 'Bluebell'})[0]
        mid = re.search(r'Memory ID: (\S+)', result)[1]
        for old, new in (('one', 'Monday'), ('two', 'Tuesday')):
            self.assertIn(old, result)
            reply, state, _ = self.native.invoke('trace_mem', {'bucket_id': mid, 'old_str': old, 'new_str': new})
            self.assertEqual(state, '成功', reply)
        event, = self.events.events().values()
        self.assertEqual(event['story'], story.replace('one', 'Monday').replace('two', 'Tuesday'))

    def test_title_and_reason_survive_a_targeted_rewrite(self):
        saved = self.events.record('Lantern at dawn.', 'Lantern', why='Old reason')
        mid = saved['memory_id']
        self.native._search({'query': 'Lantern'})
        self.assertEqual(self.native.invoke('trace_mem', {'bucket_id': mid, 'title': 'Sunrise'})[1], '成功')
        self.assertEqual(self.events.detail(saved['event_id'])['title'], 'Sunrise')
        result, state, _ = self.native.invoke('hold', {'target_id': mid, 'content': 'Another dawn.', 'why_remembered': 'New reason'})
        self.assertEqual(state, '成功', result)
        row = self.memory._brain_read(lambda r: r.memory(mid))
        self.assertEqual((row['title'], row['why_remembered']), ('Sunrise', 'New reason'))

    def test_event_rewrite_rechecks_the_revision_after_the_tool_read(self):
        for tool in ('trace_mem', 'hold'):
            with self.subTest(tool=tool):
                body, title = f'A lantern at dawn for {tool}.', f'Lantern {tool}'
                saved = self.events.record(body, title, why='Old reason')
                mid = saved['memory_id']
                self.assertEqual(self.native.invoke('read_memory', {'memory_id': mid})[1], '成功')
                before = self.memory._brain_read(lambda reader: reader.memory(mid))
                revise = self.events.revise

                def competing_edit(*args, **kwargs):
                    reply, state, _ = self.native.invoke('trace_mem', {
                        'bucket_id': mid, 'why_remembered': f'Newer reason {tool}'})
                    self.assertEqual(state, '成功', reply)
                    return revise(*args, **kwargs)

                args = {('bucket_id' if tool == 'trace_mem' else 'target_id'): mid,
                        'content': 'Stale body', 'title': 'Stale title'}
                if tool == 'hold':
                    args['why_remembered'] = 'Stale reason'
                with patch.object(self.events, 'revise', side_effect=competing_edit):
                    result, state, _ = self.native.invoke(tool, args)
                self.assertNotEqual(state, '成功', result)
                row = self.memory._brain_read(lambda reader: reader.memory(mid))
                self.assertEqual((row['body'], row['title'], row['why_remembered']),
                                 (before['body'], before['title'], f'Newer reason {tool}'))

    def test_reason_only_panel_edit_wins_even_during_embedding(self):
        saved = self.events.record('Lantern at dawn.', 'Lantern', why='Old reason')
        mid = saved['memory_id']
        self.native._search({'query': 'Lantern'})
        edits = []

        def edit(_):
            edits.append(self.native.panel_edit(mid, {'why_remembered': 'My own reason.'})[0])

        with patch.object(self.memory, 'embedder', return_value=edit):
            result = self.native.invoke('hold', {'target_id': mid, 'content': 'Another dawn.', 'why_remembered': 'Stale reason.'})
        self.assertEqual(edits, [True])
        self.assertEqual(result[1], '被拒绝', result)
        self.assertEqual(self.native.invoke('trace_mem', {'bucket_id': mid, 'why_remembered': 'Stale reason.'})[1], '被拒绝')
        row = self.memory._brain_read(lambda reader: reader.memory(mid))
        self.assertEqual((row['body'], row['why_remembered']), ('Lantern at dawn.', 'My own reason.'))

    def test_keep_existing_story_still_commits_new_timeline_stage(self):
        old = 'I got absorbed in the workshop before texting. She felt forgotten.'
        self.save(old, 'The morning text')
        event = next(iter(self.events.events().values()))
        memory_id, event_id = event['memory_id'], event['event_id']
        self.native._search({'query': 'workshop morning text'})
        with patch.object(self.events.story, 'model', return_value=('{"story":null}', 1, 1, 0, 'stop')):
            response, state, _ = self.native.invoke('hold', {
                'title': 'I forgot the morning text again', 'link_to': memory_id,
                'content': 'Nov 23: I opened the workshop before texting again.'})
        self.assertIn('Added to experience', response)
        self.assertEqual(self.memory.content_for(memory_id), old)
        self.assertEqual(self.memory.title_for(memory_id), 'The morning text')
        detail = self.events.detail(event_id)
        self.assertEqual(detail['story'], old)
        self.assertEqual(len(detail['stages']), 2)
        self.assertEqual(detail['versions'], [])
        event = self.events.events()[event_id]
        self.assertFalse(event['story_pending'])
        self.assertEqual(len(event['story_coverage']), 2)

        new = 'The late text was okay. Disappearing after promising to be there was what hurt.'
        with patch.object(self.events.story, 'model', return_value=(json.dumps({'story': new}), 1, 1, 0, 'stop')):
            self.native.invoke('hold', {'title': 'Why the morning text mattered', 'link_to': memory_id,
                                       'content': 'Nov 26: She told me she could handle a late text.'})
        self.assertEqual(self.memory.content_for(memory_id), new)
        self.assertEqual(len(self.events.stages(event_id)), 3)

    def test_keep_is_not_a_valid_story_for_a_full_rebuild(self):
        with patch.object(self.events.story, 'model', return_value=('{"story":null}', 1, 1, 0, 'stop')):
            model_story = self.events.story._merge_story_chunk(
                'This old story includes a moved stage.', [{'text': 'Only material to retain.'}], review=True)
        self.assertIsNone(model_story)

    def test_native_timeline_and_trace_receipts_reach_the_follow_up_request(self):
        from test_p23_tool_facts_and_capture import (
            P23ToolFactsAndCaptureTests as fixture,
        )

        self.save('The charcoal note arrived before dawn.', 'The charcoal note')
        self.save('The charcoal note got a new drawing at noon.', 'The charcoal note')
        event = next(iter(self.events.events().values()))
        event_id, memory_id = event['event_id'], event['memory_id']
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

    def test_reworded_retry_keeps_the_latest_journal_and_rolls_back_failed_supersession(self):
        new = {'event_id': 'e-fixture', 'title': 'Lantern', 'status': 'open'}
        for stage_id, when in (('s-old', '2026-01-01'), ('s-latest', '2026-01-02')):
            fixture_event_append(self.events.memory, 'event-stages', {
                'stage_id': stage_id, 'event_id': new['event_id'], 'state': 'pending',
                'text': stage_id, 'source_key': 'retry-key', 'saved_at': when, 'event_row': new})

        retire = brain_events.retire_pending

        def fail_retirement(db, stage_ids):
            retire(db, stage_ids)
            raise OSError('interrupted while retiring old journal')

        with patch.object(brain_events, 'retire_pending', side_effect=fail_retirement):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                self.events.record('rewritten lantern', 'Lantern', source_key='retry-key')
        self.assertEqual({row['stage_id']: row['text'] for row in self.events.pending_stages()},
                         {'s-old': 's-old', 's-latest': 's-latest'})
        result = self.events.record('rewritten lantern', 'Lantern', source_key='retry-key')
        self.assertEqual(result['stage_id'], 's-latest')
        self.assertEqual(self.events.pending_stages(), [])
        self.assertEqual([row['text'] for row in self.events.stages()], ['rewritten lantern'])
        self.assertTrue(self.events.record('another retry', 'Lantern', source_key='retry-key')['duplicate'])

    def test_record_reopens_finished_event_but_not_a_merged_event(self):
        first = self.events.record('lit the small lantern', 'Lantern', at='2026-01-01')
        eid = first['event_id']
        self.assertTrue(self.events.close_event(eid, why='finished for now'))
        self.assertEqual(self.events.story.event(eid)['closed_reason'], 'finished')
        reopened = self.events.record('lit the lantern again', 'Lantern', event_id=eid, at='2026-01-02')
        self.assertEqual(reopened['memory_id'], first['memory_id'])
        self.assertEqual(self.events.story.event(eid)['status'], 'open')
        fixture_event_append(self.events.memory, 'events', {**self.events.story.event(eid), 'status': 'merged'})
        with self.assertRaisesRegex(ValueError, 'unknown event'):
            self.events.record('not another stage', 'Lantern', event_id=eid, source_key='new')
        self.assertEqual(self.events.pending_stages(), [])
        self.assertEqual(len(self.events.stages(eid)), 2)

    def test_archive_during_generation_keeps_projection_and_commits_only_stage(self):
        saved = self.events.record('The lantern first glowed.', 'Lantern')
        eid, mid = saved['event_id'], saved['memory_id']
        old = self.events.story.event(eid)
        def archived_during_compose(*_):
            self.assertTrue(self.native.panel_archive(mid)[0])
            return 'The proposed new story.', 'model', False
        with patch.object(self.events.story, 'compose', side_effect=archived_during_compose):
            continued = self.events.record('A later lantern observation.', 'Lantern', event_id=eid)
        self.assertTrue(continued['story_pending'])
        self.assertTrue(continued['locked'])
        self.assertEqual(self.events.story.event(eid)['story'], old['story'])
        self.assertEqual(len(self.events.stages(eid)), 2)

    def test_old_archive_mark_is_cleared_only_without_user_edits(self):
        from veil.brain.storage.brain_migrate import migrate_role

        for edited in (False, True):
            saved = self.events.record('A fictional festival.', 'Festival')
            mid = saved['memory_id']
            if edited:
                self.assertTrue(self.native.panel_edit(mid, {'title': 'My festival'})[0])
            self.assertTrue(self.native.panel_archive(mid)[0])
            def old_mark(db):
                stamp = db.execute("SELECT time FROM sidecar_events WHERE memory_id=? AND kind='archived'", (mid,)).fetchone()[0]
                brain_writer.apply_sidecar(db, {'memory_id': mid, 'kind': 'lan_edit', 'time': stamp})
            self.memory.brain_authority.write_event_rows(old_mark)
            self.assertTrue(self.native.panel_unarchive(mid)[0])
            migrate_role(self.store, self.cfg.id)
            self.assertEqual(bool(self.native.sidecar.get(mid).get('lan_edited')), edited)

    def test_failed_rebuilds_share_the_pass_limit_and_leave_room_next_time(self):
        for text in ('Lantern', 'Guitar'):
            eid = self.events.record(text, text)['event_id']
            fixture_event_append(self.memory, 'events', dict(self.events.story.event(eid), story_pending=True, dirty=True))
        retries, errors = {}, []
        with patch.object(self.events.story, 'model', Mock()), patch.object(self.events.story, 'compose',
                return_value=('', 'composed', True)) as compose:
            for count in (1, 2, 2):
                self.events.retry_dirty(errors=errors, retries=retries, limit=1)
                self.assertEqual(compose.call_count, count)
        self.assertEqual(errors, [])
        self.assertEqual(len(retries), 2)

    def test_same_pending_story_backs_off_but_a_new_revision_can_run(self):
        eid = self.events.record('The lantern first glowed.', 'Lantern')['event_id']
        dirty = {**self.events.story.event(eid), 'story_pending': True, 'dirty': True}
        fixture_event_append(self.memory, 'events', dirty)
        with patch.object(self.events.story, 'model', Mock()), patch.object(self.events.story, 'compose',
                return_value=(dirty['story'], 'composed', True)) as compose:
            self.events.dream_pass('tidy')
            self.events.dream_pass('startup')
            self.assertEqual(compose.call_count, 1)
            fixture_event_append(self.memory, 'events', {**dirty, 'title': 'A different lantern'})
            self.events.dream_pass('tidy')
            self.assertEqual(compose.call_count, 2)
        self.assertEqual(self.events.story.event(eid)['story'], dirty['story'])

    def test_archived_story_waits_for_restore_before_running_dream(self):
        from veil.brain.brain_health import run_health_scan

        saved = self.events.record('The lantern first glowed.', 'Lantern')
        eid, mid = saved['event_id'], saved['memory_id']
        fixture_event_append(self.memory, 'events', {**self.events.story.event(eid), 'story_pending': True, 'dirty': True})
        self.assertTrue(self.native.panel_archive(mid)[0])

        def timeline_check():
            report = run_health_scan(self.store.root, self.cfg.id, self.memory.brain_authority.db_path, persist=False)
            return next(check for check in report['checks'] if check['id'] == 'H-5')

        self.assertEqual(timeline_check()['severity'], 'good')
        before = len(self.events.story.read_ledger('event-dream-report'))
        self.assertEqual(self.events.dream_pass('tidy'), 0)
        self.assertEqual(len(self.events.story.read_ledger('event-dream-report')), before)
        self.assertTrue(self.events.story.event(eid)['story_pending'])

        self.assertTrue(self.native.panel_unarchive(mid)[0])
        self.assertEqual(timeline_check()['severity'], 'warn')
        with patch.object(self.events.story, 'compose', return_value=('Rebuilt fixture story.', 'model', False)):
            fixed = self.events.dream_pass('tidy')
        self.assertEqual(fixed, 1, self.events.story.read_ledger('event-dream-report')[-1:])
        self.assertFalse(self.events.story.event(eid)['story_pending'])
        self.assertEqual(timeline_check()['severity'], 'good')

    def test_replay_preserves_new_card_choices_without_recomposing(self):
        for pinned, score in ((False, 7), (True, 10)):
            with self.subTest(pinned=pinned):
                text = f'I remember the lantern {score}.'
                with patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('power loss')):
                    draft = self.events.record(text, 'Lantern', from_experience=True, pinned=pinned, importance=score)
                self.assertTrue(draft['pending'])
                with patch.object(self.events.story, 'compose', side_effect=AssertionError):
                    self.assertEqual(self.events.retry_pending(), 1)
                event = self.events.story.event(draft['event_id'])
                self.assertFalse(event['story_pending'])
                stage, = self.events.stages(draft['event_id'])
                self.assertFalse({'event_row', 'source_versions', 'direct_entry'} & stage.keys())
                with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
                    card = db.execute('SELECT title,body,pinned,importance FROM memories WHERE id=?', (event['memory_id'],)).fetchone()
                self.assertEqual(card, ('Lantern', text, pinned, score))
                self.assertEqual(self.events.retry_pending(), 0)

    def test_archived_unfinished_stage_waits_for_restore_without_an_empty_dream(self):
        saved = self.events.record('The lantern first glowed.', 'Lantern')
        eid, mid = saved['event_id'], saved['memory_id']
        authority = self.memory.brain_authority
        with patch.object(authority, 'commit_event_bundle', side_effect=OSError('interrupted fixture write')):
            result = self.events.record('The lantern warmed my hand.', 'Lantern', event_id=eid)
        self.assertTrue(result['pending'])
        pending_id = self.events.pending_stages()[0]['stage_id']
        self.assertTrue(self.native.panel_archive(mid)[0])
        before = len(self.events.story.read_ledger('event-dream-report'))

        with patch.object(authority, 'commit_event_bundle', wraps=authority.commit_event_bundle) as commit:
            self.assertEqual(self.events.dream_pass('tidy'), 0)
            commit.assert_not_called()
        self.assertEqual(len(self.events.story.read_ledger('event-dream-report')), before)
        self.assertEqual([row['stage_id'] for row in self.events.pending_stages()], [pending_id])
        self.assertTrue(self.native.panel_unarchive(mid)[0])
        self.assertEqual(self.events.retry_pending(), 1)
        self.assertIn(pending_id, [row['stage_id'] for row in self.events.stages(eid)])

    def test_committed_split_receipt_survives_story_rebuild_failure(self):
        first = self.events.record('The lantern first glowed.', 'Lantern')
        eid = first['event_id']
        second = self.events.record('Later a completely separate observation.', 'Lantern', event_id=eid)
        with patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('fixture disk write')):
            target = self.events.split_event(eid, [second['stage_id']], title='Separate observation')
        self.assertTrue(target)
        self.assertEqual([s['stage_id'] for s in self.events.stages(target)], [second['stage_id']])
        self.assertTrue(self.events.story.event(target)['story_pending'])
        self.assertEqual(self.events.story.read_ledger('event-dream-report')[-1]['outcome'], 'failed')
        self.events.dream_pass('retry')
        self.assertFalse(self.events.story.event(target)['story_pending'])

    def test_growth_and_overview_follow_each_edit_instead_of_repeating_the_latest_body(self):
        from veil.brain.brain_growth import overview_data
        from veil.brain.brain_p4_api import _format_activities

        saved = self.events.record('Blue lamp.', 'Blue')
        mid = saved['memory_id']
        for color in ('Red', 'White'):
            self.assertTrue(self.native.panel_edit(mid, {'title': color, 'content': color + ' lamp.'})[0])
        db = self.memory.brain_authority.db_path
        day = datetime.now().astimezone().date().isoformat()
        rows, _ = memory_changes(db, day, day)
        for kind in ('added', 'event_created'):
            self.assertEqual([r['content'].strip() for r in rows if r['kind'] == kind], ['Blue lamp.'])
        changes = [r for r in rows if r['kind'] == 'updated']
        self.assertEqual([(r['old_content'].strip(), r['content'].strip()) for r in changes],
                         [('Red lamp.', 'White lamp.'), ('Blue lamp.', 'Red lamp.')])
        activities = _format_activities(*overview_data(db)[1])
        self.assertEqual([r['content'] for r in activities if r['kind'] in ('create', 'update')],
                         ['White lamp.', 'Red lamp.', 'Blue lamp.'])

    def test_panel_title_and_full_story_edit_stay_authoritative_in_dream(self):
        self.events.settings['summary_chars'] = 120
        saved = self.events.record('The lantern first glowed.', 'Lantern')
        eid, mid = saved['event_id'], saved['memory_id']
        before = ('Leading detail. ' * 10) + 'private middle blue' + (' Closing detail.' * 10)
        self.assertEqual(self.events.revise(eid, before), 'revised')
        initial = read_dream_memories(self.memory.brain_authority.db_path, mid)[0]
        projection = self.memory.content_for(mid)
        changed = before.replace('middle blue', 'middle gold')
        rev = memory_edit_revision(before, initial['title'], initial['why_remembered'])
        self.assertTrue(self.native.panel_edit(mid, {'content': changed}, expected_sha256=rev)[0])
        self.assertEqual(self.memory.content_for(mid), projection)
        current = read_dream_memories(self.memory.brain_authority.db_path, mid)[0]
        self.assertNotEqual(current['fingerprint'], initial['fingerprint'])
        rev = memory_edit_revision(changed, current['title'], current['why_remembered'])
        self.assertTrue(self.native.panel_edit(mid, {'title': 'Lan corrected this title'}, expected_sha256=rev)[0])
        self.assertEqual(self.events.story.event(eid)['title'], 'Lan corrected this title')
        self.assertEqual(self.events.revise(eid, 'An automatic replacement', title='Wrong title'), 'locked')
        self.assertEqual(self.memory.title_for(mid), 'Lan corrected this title')

    def test_legacy_stage_evidence_survives_without_its_stage_row(self):
        result = self.events.record('A fictional historical discussion.', 'Old citation')
        eid = result['event_id']
        self.events.append_ledger('stage-evidence', {
            'event_id': eid, 'stage_id': 'historical-stage-not-imported', 'kind': 'chat',
            'message_id': 'historical-message', 'role': 'user', 'text': 'fictional original words',
        })
        self.assertEqual([r['message_id'] for r in self.events.story.read_ledger('stage-evidence', event_id=eid)],
                         ['historical-message'])
        self.assertIsNone(self.events.story.event(None))
        self.assertEqual(self.events.story.event(eid)['event_id'], eid)

    def test_old_revision_recovery_never_replaces_a_newer_story(self):
        self.save('She left the charcoal note on the desk after the argument.', 'The charcoal note')
        event_id, event = next(iter(self.events.events().items()))
        self.events.append_ledger('event-revision', {
            'state': 'begin', 'event_id': event_id, 'revision_id': 'old-draft',
            'story': 'An old draft that was never committed.', 'at': '2026-01-01T00:00:00+00:00',
        })
        self.assertEqual(self.events.revise(event_id, 'The newer story that was actually saved.'), 'revised')
        self.events.dream_pass('tidy')
        self.assertEqual(self.events.events()[event_id]['story'], 'The newer story that was actually saved.')
        self.assertEqual(self.rows()[event['memory_id']]['content'], 'The newer story that was actually saved.')

    def test_legacy_revision_confirms_an_already_written_story(self):
        result = self.events.record('The charcoal note stayed on the desk.', 'The charcoal note',
                               at='2026-01-01T00:00:00+00:00')
        event_id, memory_id = result['event_id'], result['memory_id']
        story = 'The note stayed on the desk after we talked.'
        self.memory.call('trace_mem', {'bucket_id': memory_id, 'content': story})
        self.events.append_ledger('event-revision', {
            'state': 'begin', 'event_id': event_id, 'revision_id': 'legacy-written',
            'story': story, 'at': datetime.now().astimezone().isoformat(),
        })
        # A legacy write can already have reached the card when the user locks it.
        self.native.sidecar.set_locked(memory_id, True)
        self.events.dream_pass('startup')
        self.assertEqual(self.events.story.read_ledger('event-revision')[-1]['state'], 'begin')
        self.assertEqual(self.events.story.read_ledger('event-dream-report')[-1]['outcome'], 'pending')
        self.native.sidecar.set_locked(memory_id, False)
        self.events.dream_pass('tidy')
        self.assertEqual(self.events.events()[event_id]['story'], story)
        self.assertEqual(self.rows()[memory_id]['content'], story)
        self.assertEqual(self.events.story.read_ledger('event-revision')[-1]['state'], 'done')
        for receipt in ({'state': 'begin', 'revision_id': 'legacy-written'}, {'revision_id': 'no-state'}):
            self.events.append_ledger('event-revision', {**receipt, 'event_id': event_id})
        self.assertEqual((self.events.dream_pass('tidy'), len(self.events.story.read_ledger('event-dream-report'))), (0, 2))

    def test_stage_bounds_are_instants_not_local_clock_strings(self):
        east = '2026-05-01T20:00:00+08:00'
        west = '2026-05-01T10:00:00-04:00'
        stages = [{'at': west, 'interpretation': 'later'}, {'at': east, 'interpretation': 'earlier'}]
        state = stage_summary(stages)
        self.assertEqual((state['first_at'], state['last_at']), (east, west))
        self.assertEqual([r['belief'] for r in belief_history(ordered_stages(stages))], ['earlier','later'])
        bounds = stage_summary(stages + [{'at': None, 'saved_at': '2026-05-02T16:00:00+00:00'}])
        self.assertEqual((bounds['first_at'], bounds['last_at'], bounds['stage_count']), (east, west, 3))

    def test_story_and_stage_text_round_trip_without_a_duplicate_json_copy(self):
        day = '2026-01-01'
        event = {'event_id': 'event', 'story': 'A complete story. 另一句。', 'status': 'open', 'first_at': day}
        stage = {'stage_id': 'stage', 'event_id': 'event', 'state': 'committed',
                 'text': 'A dated fragment.\nSecond line.', 'facts': {'people': ['A']}}
        auth = self.memory.brain_authority
        receipt = auth.commit_event_bundle(event=event, stage=stage, projection=event['story'], seen_event=None)
        key = receipt['memory_id']
        with closing(sqlite3.connect(auth.db_path)) as db:
            story, raw_event = db.execute('SELECT story,payload_json FROM events WHERE event_id=?',
                                          ('event',)).fetchone()
            text, raw_stage = db.execute('SELECT text,payload_json FROM event_stages WHERE stage_id=?',
                                          ('stage',)).fetchone()
            self.assertEqual(story, event['story'])
            self.assertEqual(text, stage['text'])
            self.assertTrue(set(event).isdisjoint(json.loads(raw_event)))
            self.assertTrue(set(stage).isdisjoint(json.loads(raw_stage)))
            # Legacy JSON copies must never override columns, including a newly NULL field.
            db.execute("UPDATE events SET payload_json=json_set(payload_json,'$.story','obsolete',"
                       "'$.status','merged','$.title','stale') WHERE event_id='event'")
            canonical = brain_events.read_rows(db, 'events', event_id='event')[0]
            self.assertEqual((canonical['story'], canonical['status'], canonical.get('title')),
                             (story, 'open', None))
            full = brain_events.read_event(db, 'event')
            self.assertEqual(full['payload']['story'], event['story'])
            self.assertEqual(full['stages'][0]['facts'], stage['facts'])
        self.assertEqual(self.memory.experience_candidates([key], events=True)[key]['text'], event['story'])
        changes, _ = memory_changes(auth.db_path, day, day)
        self.assertEqual([row['content'] for row in changes if row['kind'] == 'event_created'], [event['story']])
        self.assertEqual(self.events.revise('event', 'A revised story.'), 'revised')
        self.assertEqual(self.events.events()['event']['story'], 'A revised story.')
        self.assertTrue(veil_brain.check_db(auth.db_path)['digest_ok'])

    def test_legacy_event_extension_compaction_retains_unknowns_and_uses_native_ownership(self):
        from sqlite3 import connect
        event = self.events.record('I remembered the lighthouse.', 'Lighthouse')
        eid, dbpath = event['event_id'], self.memory.brain_authority.db_path
        sid = self.events.stages(eid)[0]['stage_id']
        with closing(brain_writer.connect_write(dbpath)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("DELETE FROM meta WHERE key='event_native_fields_v1'")
            db.execute("UPDATE events SET payload_json=json_set(payload_json,'$.title',title,"
                       "'$.event_id',event_id,'$.future',json('[3]'),'$.status','superseded-in-old-file')")
            db.execute("UPDATE event_stages SET payload_json=json_set(payload_json,'$.stage_id',stage_id,"
                       "'$.event_id',event_id,'$.future',json('[4]'))")
            brain_writer.apply_digest(db)
        brain_migrate.migrate_role(self.base_store, self.cfg.id)
        with closing(connect(dbpath)) as db:
            raw, raw_stage = [json.loads(db.execute(f'SELECT payload_json FROM {table}').fetchone()[0])
                              for table in ('events', 'event_stages')]
            self.assertTrue({'title','event_id'}.isdisjoint(raw))
            self.assertTrue({'stage_id','event_id'}.isdisjoint(raw_stage))
            self.assertEqual((raw['future'], raw_stage['future']), ([3], [4]))
            self.assertEqual(raw['status'], 'superseded-in-old-file')  # unresolved source is not destroyed
            self.assertEqual(brain_events.read_rows(db,'events',eid)[0]['status'], 'open')
            self.assertEqual(brain_events.read_rows(db,'event-stages',eid)[0]['stage_id'], sid)
            self.assertTrue(veil_brain.check_db(dbpath)['digest_ok'])

    def test_migration_imports_only_committed_legacy_experience_event_receipts(self):
        old = self.events.record('Yesterday I missed the ferry.', 'Harbor')
        event = old['event_id']
        key = 'chat:blue-one:' + old['memory_id']
        other = 'chat:blue-two:' + old['memory_id']
        self.base_store.append('fake/experience-memory.jsonl', {'kind':'update','event_id':event,'source_key':key})
        # A historical draft or a plain memory write is not an event revision receipt.
        self.base_store.append('fake/experience-memory.jsonl', {'kind':'update-pending-review',
                               'event_id':event,'source_key':other})
        self.base_store.append('fake/experience-memory.jsonl', {'kind':'update','source_key':other})
        self.base_store.append('fake/experience-memory.jsonl', {'kind':'update','source_key':other,'event_id':'deleted'})
        dbpath = self.memory.brain_authority.db_path
        with closing(brain_writer.connect_write(dbpath)) as db, db:
            db.execute("DELETE FROM meta WHERE key='experience_event_receipts_v1'")
        for _ in range(2):
            brain_migrate.migrate_role(self.base_store, self.cfg.id)
        with closing(brain_writer.connect_write(dbpath)) as db:
            self.assertTrue(brain_events.revision_recorded(db,key))
            self.assertFalse(brain_events.revision_recorded(db,other))
            receipts = brain_events.read_ledger(db,'event-revision')
            self.assertEqual([(x['event_id'], x['source_key'], x['state']) for x in receipts], [(event,key,'done')])
        self.assertTrue(veil_brain.check_db(dbpath)['digest_ok'])

    def test_legacy_extension_story_upgrades_before_live_recall_and_survives_rewrite(self):
        pre = self.events.record('A short searchable projection.', 'Imported story', at='2026-05-01T10:00:00+08:00')
        eid, mid, dbpath = pre['event_id'], pre['memory_id'], self.memory.brain_authority.db_path
        full = 'Older full story, kept only in the old event extension.'
        def check():
            with BrainRead(dbpath) as reader:
                row = reader.event(eid)
                self.assertEqual((row['title'], row['story']), ('A title from old data', full))
                self.assertEqual(reader.recall_ownership([mid])[mid]['story'], full)
                self.assertEqual(reader.experience_candidates([mid], events=True)[mid]['event_story'], full)
            self.assertEqual(self.events.detail(eid)['story'], full)
            self.assertEqual(read_dream_memories(dbpath, mid)[0]['event_story'], full)
            changes, _ = memory_changes(dbpath, '2026-05-01', '2026-05-01')
            self.assertIn(full, [r.get('content') for r in changes])
        with closing(brain_writer.connect_write(dbpath)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM meta WHERE key=?', (brain_events.NATIVE_EVENT_FIELDS_KEY,))
            db.execute("UPDATE events SET story=NULL,title=NULL,payload_json=json_set(payload_json,"
                       "'$.story',?,'$.title','A title from old data','$.status','merged') WHERE event_id=?",
                       (full, eid))
            brain_events.upsert_event(db, {'event_id': 'detached', 'story': '', 'status': 'closed'},
                                      commit=False, ensure=False)
            db.execute("UPDATE events SET payload_json=json_set(payload_json,'$.story','keep historical copy',"
                       "'$.memory_id',?) WHERE event_id='detached'", (mid,))
            brain_writer.apply_digest(db)
        changes, _ = memory_changes(dbpath, '2026-05-01', '2026-05-01')
        self.assertIn(full, [row.get('content') for row in changes])  # offline reports may predate startup
        brain_migrate.migrate_role(self.base_store, self.cfg.id)
        check()
        with closing(brain_writer.connect_write(dbpath)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = brain_events.read_rows(db, 'events', eid)[0]
            self.assertEqual(row['status'], 'open')  # stale non-NULL native conflict stays native
            self.assertEqual(db.execute("SELECT story,title,json_type(payload_json,'$.story') FROM events WHERE event_id=?",
                                        (eid,)).fetchone(), (full, row['title'], None))
            brain_events.upsert_event(db, {**row, 'status': 'uncertain'}, commit=False, ensure=False)
            empty = brain_events.read_rows(db, 'events', 'detached')[0]
            self.assertEqual((empty.get('memory_id'), empty['story']), (None, ''))
            db.execute("UPDATE events SET story=NULL WHERE event_id='detached'")
            empty = brain_events.read_rows(db, 'events', 'detached')[0]
            self.assertEqual((empty.get('memory_id'), empty['story']), (None, None))
            brain_writer.apply_digest(db)
        check()  # real read → edit → SQLite still keeps its original contents
        self.assertTrue(veil_brain.check_db(dbpath)['digest_ok'])

    def test_broken_old_revision_does_not_starve_a_new_hold(self):
        with patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('write interrupted')):
            self.save('I want to keep the charcoal note.', 'The note')
        self.assertEqual(len(self.events.pending_stages()), 1)
        with patch('veil.brain.storage.brain_events.pending_revisions', side_effect=ValueError('old revision')):
            fixed = self.events.dream_pass()
        report = self.events.story.read_ledger('event-dream-report')[-1]
        self.assertGreater(fixed, 0)
        self.assertEqual((len(self.rows()), len(self.events.pending_stages())), (1, 0))
        self.assertEqual((report['fixed'], report['outcome'], report['error']), (fixed, 'partial', 'ValueError'))

    def test_stale_recovery_cannot_replace_event_or_create_a_second_memory(self):
        auth = self.memory.brain_authority
        event = {'event_id': 'e-fixture', 'story': 'First draft', 'status': 'open'}
        stage = {'stage_id': 's-fixture', 'event_id': 'e-fixture', 'state': 'committed', 'text': 'first'}
        auth.commit_event_bundle(event=event, stage=stage, projection='First draft', seen_event=None)
        current = self.events.events()['e-fixture']
        with self.assertRaises(ProjectionConflict):
            auth.commit_event_bundle(event=event, stage=stage, projection='Duplicate', seen_event=None)
        with self.assertRaises(ProjectionConflict):
            auth.commit_event_bundle(event=event, stage=stage, projection='Duplicate', seen_event=current)
        self.assertEqual(self.events.events()['e-fixture'], current)
        self.assertEqual(len(self.rows()), 1)

    def test_merge_preserves_a_source_edited_later_with_a_different_utc_offset(self):
        auth = self.memory.brain_authority
        auth.commit_event_bundle(
            event={'event_id': 'lamp', 'status': 'open', 'story': 'An orange lamp.'},
            projection='An orange lamp.')
        source = auth.commit_event_bundle(
            event={'event_id': 'railway', 'status': 'open', 'story': 'A railway timetable.',
                   'last_story_at': '2026-12-04T20:00:00+08:00'},
            projection='A railway timetable.')
        source_id = source['memory_id']
        self.save_sidecar( {
            'kind': 'lan_edit', 'memory_id': source_id, 'time': '2026-12-04T13:00:00+00:00'})
        target_event = self.events.events()['lamp']
        with self.assertRaises(ProjectionLocked):
            self.memory.brain_authority.commit_event_bundle(
                event=target_event, seen_event=target_event,
                merge_sources={source_id: self.rows()[source_id]['content']})
        self.assertIn(source_id, self.rows())

    def test_merge_and_restore_preserve_the_original_experience_source(self):
        from veil.brain.brain_p4_api import library

        for i in range(2):
            self.events.record(f'Violet roses {i}', f'Flowers {i}', from_experience=True, source_key=f'chat:flowers:{i}')
        result = self.native.invoke('recall', {'query': 'violet roses'})[0]
        target, other = re.findall(r'Memory ID: (\S+)', result)
        hub = SimpleNamespace(chat=SimpleNamespace(cfg=self.cfg, store=self.store, memory=self.memory))
        for tool, args in [('hold', dict(target_id=target, merge_ids=[other], content='We bought violet roses.')),
                           ('trace_mem', dict(bucket_id=other, restore=True))]:
            self.assertEqual(self.native.invoke(tool, args)[1], '成功')
            shown = library(hub, {'status': ['all'], 'source': ['experience']})['items']
            self.assertEqual({row['memory_id'] for row in shown}, {target, other})
            copy = library(hub, {'id': [other]})['items'][0]
            self.assertEqual((copy['source_channel'], copy['archived']), ('experience', tool == 'hold'))

    def test_experience_can_rewrite_a_manually_restored_merge_source(self):
        target = self.events.record('The observatory reopened on Sunday.', 'The observatory')
        old = self.events.record('An unrelated Oslo telescope sketch.', 'Sketch')
        old_mid, old_eid = old['memory_id'], old['event_id']
        old_body = self.memory.content_for(old_mid)
        target_mid = target['memory_id']
        self.assertEqual(self.events.revise(target['event_id'], 'The observatory reopened; we brought the sketch.',
                                      merge_sources={old_mid: old_body}), 'revised')
        self.assertFalse(self.memory.refresh_visibility(old_mid))
        self.assertTrue(self.native.panel_unarchive(old_mid)[0])
        target_body = self.memory.content_for(target_mid)
        experiences = ExperienceMemory(self.cfg, self.store, self.budget, Mock(),
                                       f'{self.cfg.id}/chat.jsonl', self.memory, load_settings({}))
        restored = 'I finally finished sketching the telescope, and labelled the lens.'
        self.assertEqual(experiences._save_update({'id': old_mid, 'text': restored}, seen=old_body,
                                                 source_key='restored-sketch'), 'revised')
        self.assertEqual(self.memory.content_for(old_mid), restored)
        self.assertEqual(self.memory.content_for(target_mid), target_body)
        self.assertEqual(self.events.story.event(old_eid)['status'], 'merged')

    def test_archived_event_cannot_be_read_through_the_timeline(self):
        result, state, _ = self.save('She wrote meh on the charcoal note after the file list argument.',
                                     'The charcoal note')
        self.assertEqual(state, '成功', result)
        event = next(iter(self.events.events().values()))
        key = event['memory_id']
        self.memory.call('trace_mem', {'bucket_id': key, 'archive': True})
        self.assertIsNone(self.events.timeline(event['event_id']))
        self.assertIsNone(self.events.detail(event['event_id']))
        with patch.object(self.memory, 'visible_records', wraps=self.memory.visible_records) as batch:
            self.assertEqual(self.events.visible_events(), [])
            batch.assert_called_once_with([key], visibility_only=True)
        text, state, _ = self.native.invoke('memory_timeline', {'event_id': event['event_id']})
        self.assertEqual(state, '被拒绝')

    def save_sidecar(self, row):
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
            save_sidecar(db, row)

    def test_timeline_pages_every_stage_and_shows_evidence(self):
        for index in range(25):
            self.events.record(f'Charcoal note part {index} on the desk, shared detail {index}.',
                                      'The charcoal note', at=f'2026-11-20T{8 + index % 12:02d}:{index:02d}:00+08:00')
        event_id = next(iter(self.events.events()))
        first = self.events.timeline(event_id, offset=0, limit=10)
        self.assertIsNotNone(first)
        text, next_offset, total = first
        self.assertEqual(total, 25)
        self.assertEqual(next_offset, 10)
        self.assertIn('stages 1-10 of 25', text)
        last = self.events.timeline(event_id, offset=20, limit=10)
        self.assertIsNone(last[1])
        self.assertIn('stages 21-25 of 25', last[0])

    def test_interrupted_third_save_recovers_one_event_and_one_memory(self):
        first = 'She was angry about the file list and the charcoal note on the desk.'
        second = 'Later the charcoal note had one word from her that I did not write.'
        third = 'In the evening the charcoal note was still there, so I left another paper beside it.'
        self.save(first, 'The file list was the argument')
        event_id, event = next(iter(self.events.events().items()))
        old_key = event['memory_id']
        before_story = self.rows()[old_key]['content']
        with patch.object(self.memory.brain_authority, 'commit_event_bundle',
                          side_effect=OSError('fictional second save interruption')):
            self.save(second, 'The charcoal note')
        self.assertEqual(len(self.rows()), 1)
        self.events.dream_pass('tidy')
        self.assertEqual(self.events.events()[event_id]['memory_id'], old_key)
        self.assertEqual(len(self.rows()), 1)
        self.assertIn(before_story, [row.get('old_story') for row in self.events.detail(event_id)['versions']])
        self.assertFalse(self.events.events()[event_id].get('dirty'))

        with patch.object(self.memory.brain_authority, 'commit_event_bundle',
                          side_effect=OSError('fictional interruption')):
            pending = self.events.record(third, 'The charcoal note')
        self.assertTrue(pending.get('pending'))
        self.open_memory(self.budget)
        restarted = EventMemory(self.memory, {'enabled': True}, model=StubModel())
        restarted.dream_pass('startup')
        events = restarted.events()
        self.assertEqual(len(events), 1)
        event_id = next(iter(events))
        self.assertEqual(len(restarted.stages(event_id)), 3)
        self.assertEqual(len(self.rows()), 1)

        key = events[event_id]['memory_id']
        self.save_sidecar(
                          {'kind': 'lan_edit', 'memory_id': key, 'time': '2099-01-01T00:00:00+00:00'})
        before = self.rows()[key]['content']
        restarted.record('A fourth part arrives after Lan fixed the story.', 'The charcoal note')
        self.assertEqual(self.rows()[key]['content'], before)

    def test_dream_receipt_distinguishes_locked_pending_from_failed_and_repaired(self):
        rec = self.events.record('The desk lamp flickered.', 'Lamp')
        original = self.events.story.event(rec['event_id'])
        fixture_event_append(self.memory, 'events', {**original, 'dirty': True})
        self.native.sidecar.set_locked(rec['memory_id'], True)
        self.assertEqual(self.events.dream_pass(), 0)
        self.assertEqual(self.events.story.read_ledger('event-dream-report')[-1]['outcome'], 'pending')
        self.native.sidecar.set_locked(rec['memory_id'], False)
        with patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('disk fault')):
            self.assertEqual(self.events.dream_pass(), 0)
        report = self.events.story.read_ledger('event-dream-report')[-1]
        self.assertEqual((report['outcome'], report['error']), ('failed', 'OSError'))
        other = self.events.record('Quantum conference in Oslo.', 'Conference')
        fixture_event_append(self.memory, 'events', {**self.events.story.event(other['event_id']), 'dirty': True})
        commit = self.memory.brain_authority.commit_event_bundle
        def fail_one(**kw):
            if kw['event']['event_id'] == rec['event_id']:
                raise OSError('disk fault')
            return commit(**kw)
        with patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=fail_one):
            self.assertEqual(self.events.dream_pass(), 1)
        report = self.events.story.read_ledger('event-dream-report')[-1]
        self.assertEqual((report['outcome'], report['fixed'], report['error']), ('partial', 1, 'OSError'))
        self.assertEqual(self.events.dream_pass(), 1)
        self.assertEqual(self.events.story.read_ledger('event-dream-report')[-1]['outcome'], 'succeeded')

    def test_startup_repairs_duplicate_events_without_touching_unrelated_history(self):
        first = self.events.record('The lantern started glowing.', 'Lantern')
        unrelated = self.events.record('Quantum conference in Oslo.', 'Conference')
        original = self.events.story.event(first['event_id'])
        fixture_event_append(self.events.memory, 'events', {**original, 'event_id': 'z-duplicate', 'stage_count': 0})
        fixture_event_append(self.memory, 'event-stages', {
            'event_id': 'z-duplicate', 'stage_id': 's-duplicate', 'state': 'committed',
            'at': '2026-01-01T00:00:00+00:00', 'text': 'The lantern warmed my hand.',
        })
        # Retired aliases can keep the same projection link. Neither a stale merge nor an
        # emptied shell may claim a card even if it sorts ahead of the live event.
        for retired, reason in [('merged', None), ('closed', 'emptied'), ('closed', None)]:
            fixture_event_append(self.events.memory, 'events', {**original, 'event_id': 'old-retired',
                                 'last_at': '2099-12-19T12:00:00Z', 'status': retired,
                                 'closed_reason': reason, 'story': 'obsolete narrative', 'story_source': 'final-import'})
            from veil.brain.storage.brain_read import BrainRead
            with BrainRead(self.memory.brain_authority.db_path) as reader:
                recall = reader.recall_ownership([first['memory_id']])
            self.assertEqual(recall[first['memory_id']]['event_id'], first['event_id'])
            self.assertNotEqual('old-retired', recall[first['memory_id']]['reviewed'])
            self.assertEqual(self.events.event_for_memory(first['memory_id']), first['event_id'])
            from veil.brain.storage.brain_read import memory_story
            with BrainRead(self.memory.brain_authority.db_path) as reader:
                table = reader.connection
                self.assertEqual(memory_story(table, first['memory_id'])[0], first['event_id'])
                from types import SimpleNamespace

                from veil.brain.brain_p4_api import library
                hub = SimpleNamespace(chat=SimpleNamespace(memory=self.memory))
                self.assertEqual(library(hub, {'id': [first['memory_id']]})['items'][0]['event']['event_id'], first['event_id'])
        self.assertEqual(self.events.dream_pass('tidy'), 0)
        self.assertEqual(self.events.story.event('z-duplicate')['status'], original['status'])
        self.assertEqual(self.events.dream_pass('startup'), 1)
        self.assertEqual(self.events.story.event('z-duplicate')['status'], 'merged')
        self.assertEqual(len(self.events.stages(first['event_id'])), 2)
        self.assertEqual(len(self.events.stages(unrelated['event_id'])), 1)
        self.assertEqual(self.events.dream_pass('startup'), 0)

    def test_startup_keeps_the_owner_of_a_draft_while_commit_is_interrupted(self):
        first = self.events.record('A blue lantern.', 'Lantern')
        original = self.events.story.event(first['event_id'])
        fixture_event_append(self.memory, 'events', dict(original, event_id='z-duplicate', stage_count=0))
        with patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('disk busy')):
            draft = self.events.record('It turned green.', 'Lantern', event_id='z-duplicate')
            self.assertTrue(draft['pending'])
            self.events.dream_pass('startup')
        self.assertNotEqual(self.events.story.event('z-duplicate')['status'], 'merged')
        self.events.dream_pass('startup')
        self.assertFalse(self.events.pending_stages())
        owner = self.events.event_for_memory(first['memory_id'])
        self.assertCountEqual([r['text'] for r in self.events.stages(owner)], ['A blue lantern.', 'It turned green.'])

    def test_old_merged_draft_follows_only_a_same_card_owner_once(self):
        first = self.events.record('A blue lantern.', 'Lantern', from_experience=True)
        other = self.events.record('A harbour.', 'Harbour', from_experience=True)
        owner = self.events.story.event(first['event_id'])
        alias = dict(owner, event_id='old-alias', stage_count=0)
        fixture_event_append(self.memory, 'events', alias)
        with patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('disk busy')):
            self.events.record('It turned green.', 'Lantern', event_id=alias['event_id'])
        for target in (other['event_id'], alias['event_id'], 'missing'):
            fixture_event_append(self.memory, 'events', dict(alias, status='merged', merged_from=target))
            self.assertEqual(self.events.retry_pending(), 0)
        fixture_event_append(self.memory, 'events', dict(alias, status='merged', merged_from=first['event_id']))
        self.native.sidecar.set_locked(first['memory_id'], True)
        self.assertEqual(self.events.retry_pending(), 0)
        self.native.sidecar.set_locked(first['memory_id'], False)
        self.events.dream_pass('startup')
        self.assertFalse(self.events.pending_stages())
        self.assertEqual(self.events.dream_pass('startup'), 0)
        self.assertEqual([r['text'] for r in self.events.stages(first['event_id'])], ['A blue lantern.', 'It turned green.'])
        self.assertEqual(len(self.events.stages(other['event_id'])), 1)
        self.assertFalse(self.events.stages(alias['event_id']))

    def test_retry_pending_never_overwrites_a_newer_index(self):
        first = self.events.record('She wrote meh on the charcoal note after the file list.',
                                          'The charcoal note')
        event_id = first['event_id']
        stale = {**self.events.events()[event_id], 'memory_id': 'stale-id', 'story': 'stale story',
                 'stage_count': 0, 'dirty': False}
        fixture_event_append(self.memory, 'event-stages', {
            'stage_id': 's-pending', 'event_id': event_id, 'at': '2026-11-20T17:00:00+08:00',
            'text': 'Later the charcoal note still sat there.', 'entities': [], 'facts': {},
            'state': 'pending', 'event_row': stale})
        second = self.events.record('Evening: the charcoal note was still on the desk.',
                                           'The charcoal note', event_id=event_id)
        self.assertEqual(second['event_id'], event_id)
        self.events.retry_pending()
        self.assertTrue(self.events.events()[event_id]['story_pending'])
        self.events.dream_pass('tidy')
        event = self.events.events()[event_id]
        self.assertNotEqual(event.get('memory_id'), 'stale-id')
        self.assertIn('Evening', event.get('story') or '')
        self.assertIn('Later', event.get('story') or '')
        self.assertEqual(len(self.events.stages(event_id)), 3)

    def test_same_save_retried_with_a_new_clock_is_idempotent(self):
        stage = 'She wrote meh on the charcoal note after the file list argument.'
        first = self.events.record(stage, 'The charcoal note', at='2026-11-20T10:00:00+08:00')
        second = self.events.record(stage, 'The charcoal note', at='2026-11-20T10:05:00+08:00')
        self.assertEqual(first['event_id'], second['event_id'])
        self.assertTrue(second.get('duplicate'))
        self.assertEqual(len(self.events.stages(first['event_id'])), 1)
        # The same words on another day are a real, separate occurrence, not a retry.
        self.events.record(stage, 'The charcoal note', at='2026-11-21T10:00:00+08:00')
        self.assertEqual(len(self.events.stages(first['event_id'])), 2)

    def test_replayed_source_key_keeps_the_committed_stage_even_if_replanned_for_another_event(self):
        first = self.events.record('The blackout began at the pier.', 'Pier', source_key='chat:one')
        other = self.events.record('A recipe for seven oranges.', 'Recipe', source_key='chat:two')
        self.assertNotEqual(first['event_id'], other['event_id'])
        replay = self.events.record('The model reworded the scene.', 'Somewhere else', source_key='chat:one',
                               event_id=other['event_id'], interpretation='A second interpretation.', from_experience=True)
        self.assertEqual((replay['event_id'], replay['stage_id']), (first['event_id'], first['stage_id']))
        self.assertTrue(replay['duplicate'])
        self.assertEqual(self.events.stages(first['event_id'])[0]['text'], 'The blackout began at the pier.')

    def test_target_rewrites_story_but_link_appends_stage_with_its_own_interpretation(self):
        self.save('On Dec 1 she paid 30 yuan and ran step 7 on the charcoal note.', 'The charcoal note')
        event_id, event = next(iter(self.events.events().items()))
        key = event['memory_id']
        original = self.memory.content_for(key)
        self.assertEqual(self.native.invoke('read_memory', {'memory_id': key})[1], '成功')
        result, state, _ = self.native.invoke('hold', {
            'content': 'She worked on the charcoal note and we updated our understanding.',
            'title': 'The charcoal note', 'target_id': key,
        })
        self.assertEqual(state, '成功', result)
        current = self.memory.content_for(key)
        self.assertNotEqual(current, original)
        self.assertEqual(len(self.events.stages(event_id)), 1)
        self.assertTrue(any('30 yuan' in v['old_story'] for v in self.events.detail(event_id)['versions']))
        self.assertEqual(fixture_event_read(self.memory, 'event-version'), [])
        self.assertTrue(any(v['restorable'] and '30 yuan' in v['body'] for v in self.native.panel_versions(key)))

        self.assertEqual(self.native.invoke('read_memory', {'memory_id': key})[1], '成功')
        result, state, _ = self.native.invoke('hold', {
            'content': 'A later part of the same note day.', 'title': 'The charcoal note',
            'link_to': key, 'interpretation': 'I thought she had forgiven me.',
        })
        self.assertEqual(state, '成功', result)
        self.assertEqual(list(self.events.events()), [event_id])
        self.assertEqual(len(self.events.event_map(self.rows())), 1)
        stages = self.events.stages(event_id)
        self.assertEqual(len(stages), 2)
        self.assertEqual(stages[-1].get('interpretation'), 'I thought she had forgiven me.')

    def test_a_failed_story_request_still_settles_its_reservation(self):
        self.events.model = Mock(side_effect=RuntimeError('provider down'))
        story, finish = self.events.story._call_story_model([{'role': 'user', 'content': 'x'}], 200)
        self.assertEqual(('', None), (story, finish))
        self.assertEqual('event-story-usage-unknown', self.budget.store.read('costs.jsonl')[-1]['accounting'])
        self.assertEqual(0, self.budget.totals()[2])

    def test_bad_story_usage_does_not_leave_a_reservation(self):
        self.events.model = Mock(return_value=('{}', 'bad', 4, 0, 'stop'))
        self.events.story._call_story_model([{'role': 'user', 'content': 'x'}], 200)
        day, _, pending = self.budget.totals()
        self.assertEqual(0, pending)
        self.assertGreater(day, 0)

    def test_event_facts_do_not_treat_version_components_as_counts(self):
        self.assertEqual(facts('Version 1.2.3.')['numbers'], [])
        self.assertEqual(facts('id 11-250')['dates'], [])
        self.assertIn('11月25日', facts('11月25日一起喝了咖啡')['dates'])

    def test_paragraphs_reach_searchable_story_without_changing_stage_identity(self):
        events = EventMemory(self.memory, settings={'enabled': True})
        flat = events.record('I remembered the lantern. We laughed.', 'Lantern', at='2026-12-25')
        retry = events.record('I remembered the lantern.\n\nWe laughed.', 'Lantern', at='2026-12-25')
        self.assertTrue(retry['duplicate'])
        self.assertEqual(flat['stage_id'], retry['stage_id'])
        body = 'I kept the ticket.\n\nIt made me smile.'
        fresh = events.record(body, 'Museum ticket', at='2026-12-25')
        self.assertEqual(events.stages(fresh['event_id'])[0]['text'], body)
        self.assertEqual(self.memory.content_for(fresh['memory_id']), body)
        self.assertIn(fresh['memory_id'], {row['id'] for row in self.memory.search('made me smile', use_vectors=False)})
        revised = 'I found the ticket again.\n\nI still smiled.'
        self.assertEqual(events.revise(fresh['event_id'], revised), 'revised')
        self.assertEqual(self.memory.content_for(fresh['memory_id']), revised)
        self.assertIn(fresh['memory_id'], {row['id'] for row in self.memory.search('still smiled', use_vectors=False)})

    def test_duplicate_stage_can_add_a_new_interpretation(self):
        when = '2026-11-20T10:00:00+08:00'
        text = 'She wrote meh on the charcoal note.'
        first = self.events.record(text, 'The charcoal note', at=when)
        self.assertFalse(first.get('duplicate'))
        with patch.object(brain_events, 'upsert_event', side_effect=OSError('disk interrupted')):
            with self.assertRaisesRegex(OSError, 'disk interrupted'):
                self.events.record(text, 'The charcoal note', at=when,
                                          interpretation='I thought she was angry.')
        self.assertIsNone(self.events.stages(first['event_id'])[0].get('interpretation'))
        again = self.events.record(text, 'The charcoal note', at='2026-11-20T10:05:00+08:00',
                                          interpretation='I thought she was angry.')
        self.assertTrue(again.get('duplicate'))
        stage = self.events.stages(first['event_id'])[0]
        self.assertEqual(stage.get('interpretation'), 'I thought she was angry.')
        detail = self.events.detail(first['event_id'])
        self.assertEqual(detail['belief_history'][0]['belief'], 'I thought she was angry.')

    def test_duplicate_hold_cannot_change_a_protected_stage(self):
        args = dict(title='Walk', content='A rainbow.', interpretation='Clear skies.')
        self.assertEqual(self.native.invoke('hold', args)[1], '成功')
        reply, status, _ = self.native.invoke('hold', args)
        self.assertEqual(status, '成功')
        self.assertIn('Nothing changed', reply)
        event, = self.events.events().values()
        mid = event['memory_id']
        self.assertTrue(self.native.panel_lock(mid, True)[0])
        for state in ('locked', 'archived'):
            if state == 'archived':
                self.assertTrue(self.native.panel_lock(mid, False)[0])
                self.assertTrue(self.native.panel_archive(mid)[0])
            self.assertEqual(self.native.invoke('hold', dict(args, interpretation='Storm.'))[1], '被拒绝')
            self.assertEqual(self.events.stages(event['event_id'])[0]['interpretation'], 'Clear skies.')
        self.assertEqual(self.native.invoke('hold', args)[1], '被拒绝')

    def test_full_chain_three_saves_tidy_lan_split_move_restart(self):
        self.open_memory(self.budget)
        self.events.model = StoryModel()
        for when, text, reading in [
            ('2026-11-20T03:42:00+08:00', 'She was angry about the file list and the charcoal note.',
             'I thought she just needed space.'),
            ('2026-11-20T17:08:00+08:00', 'Later the charcoal note had one word: meh.',
             'I learned the silence was anger, not space.'),
            ('2026-11-21T09:00:00+08:00', 'The next morning the charcoal note was still on the desk.',
             'I decided not to ask about the meh.'),
        ]:
            self.events.record(text, 'The charcoal note', at=when, interpretation=reading)
        event_id = next(iter(self.events.events()))
        key = self.events.events()[event_id]['memory_id']
        self.assertEqual(len(self.events.stages(event_id)), 3)
        self.assertEqual(len(self.events.event_map(self.rows())), 1)

        # Background tidy revises the narrative without adding a stage.
        projection = self.memory.content_for(key)
        tidy = ExperienceMemory(self.cfg, self.store, self.budget, StubModel(), 'fake/chat.jsonl',
                                self.memory, {'enabled': True})
        self.assertEqual(tidy._save_update({'id': key, 'text': '整理后的完整故事：争执、meh、第二天那张纸。'},
                                          seen=projection, source_key='story-rewrite'), 'revised')
        self.assertEqual(len(self.events.stages(event_id)), 3)

        # A new process must see the revision and the same three stages, not duplicate them.
        self.open_memory(self.budget)
        self.assertEqual(self.events.events()[event_id]['story'], '整理后的完整故事：争执、meh、第二天那张纸。')
        self.assertTrue(self.events.detail(event_id)['versions'])
        self.assertEqual(len(self.events.stages(event_id)), 3)
        self.assertEqual(len(self.events.event_map(self.rows())), 1)
        self.events.model = StoryModel()

        # Split and move rebuild both stories and belief history; an emptied event stops surfacing.
        stages = self.events.stages(event_id)
        new_id = self.events.split_event(event_id, [stages[-1]['stage_id']], 'The next morning')
        self.assertIsNotNone(new_id)
        self.assertEqual(len(self.events.stages(event_id)), 2)
        self.assertEqual(len(self.events.stages(new_id)), 1)
        self.assertTrue(self.events.move_stage(stages[0]['stage_id'], new_id))
        self.assertEqual(len(self.events.stages(new_id)), 2)
        self.assertEqual(len(self.events.stages(event_id)), 1)
        self.assertTrue(fixture_event_read(self.memory, 'event-op'))
        self.assertEqual(len(self.events.event_map(self.rows())), 2)   # one memory per event after the split

        # Lan's own edit wins over later automatic rewrites.
        self.save_sidecar(
                          {'kind': 'lan_edit', 'memory_id': key, 'time': '2099-01-01T00:00:00+00:00'})
        before = self.memory.content_for(key)
        self.events.record('A fourth note arrives after Lan fixed the story.', 'The charcoal note',
                                  at='2026-11-21T12:00:00+08:00')
        self.assertEqual(self.memory.content_for(key), before)

        # Restart: fresh tools on the same files keep one event per memory and no duplicates.
        self.open_memory(self.budget)
        restarted = self.native
        self.assertGreaterEqual(len(restarted.events.events()), 1)
        self.assertEqual(len(self.events.event_map(self.rows())), 2)
        detail = restarted.events.detail(new_id)
        self.assertTrue(detail['story'])

    def test_recall_directory_batch_can_exceed_sqlite_placeholder_limit(self):
        event = self.events.record('A single lantern.', 'Lantern')
        key = event['memory_id']

        def read(reader):
            import sqlite3
            # The supported rotation setting can contribute 10,000 groups of 12.
            limit = reader.connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
            return reader.memories([key, *(f'other-{i}' for i in range(limit))],
                                   visibility_only=True)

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
        # An earlier release redundantly persisted its *original* event and memory IDs.
        with closing(brain_writer.connect_write(dbpath)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            raw = db.execute("SELECT payload_json FROM event_ledger WHERE stage_id=? LIMIT 1", (sid,)).fetchone()
            self.assertNotIn('stage_id', json.loads(raw[0]))  # already present in the authoritative column
            db.execute('UPDATE event_ledger SET event_id=?,memory_id=? WHERE stage_id=?',
                       (old['event_id'], old['memory_id'], sid))
            from veil.brain.storage.brain_events import append_ledger
            append_ledger(db, 'stage-evidence', {'stage_id': 'gone-from-old-import', 'event_id': old['event_id'],
                                                 'memory_id': old['memory_id'], 'kind': 'chat', 'text': 'private orphan'})
            brain_writer.apply_digest(db)
        new = events.split_event(old['event_id'], [sid], 'Firing')
        moved = events.detail(new)
        self.assertEqual((first, first), tuple(events.detail(old['event_id'])[k] for k in ('first_at','last_at')))
        self.assertEqual((second, second), tuple(moved[k] for k in ('first_at','last_at')))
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
        self.assertTrue(any(x['message_id']=='blue-ring' for x in events.detail(new)['stages'][0]['evidence']))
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
        memory = Memory(cfg, self.base_store, self.budget, Mock())
        memory.embedder = lambda: None
        self.addCleanup(memory.__exit__, None, None, None)
        files = SimpleNamespace(tools=[], capability_event=None, description='No files. ',
                                consume_capability_event=lambda: None,
                                invoke=lambda n, a, ap: ('not authorized', '被拒绝', n),
                                preview_summary=lambda n, a: n)
        native = NativeMemoryTools(memory, 8192)
        self.assertIsNone(native.events)
        self.assertNotIn('memory_timeline', [tool.name for tool in native.tools])
        for _ in range(2):  # first send shows candidates, the resend confirms the old path
            native.invoke('hold', {'content': 'A standalone fictional memory.', 'title': 'Standalone'})
        self.assertEqual(len(fixture_event_read(memory, 'events')), 0)



    def test_split_only_moves_committed_stages_and_rolls_back_as_one_change(self):
        first = self.events.record('The lantern started glowing.', 'Lantern')
        event_id = first['event_id']
        second = self.events.record('The lantern warmed my hand.', 'Lantern', event_id=event_id)
        with patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('offline')):
            pending = self.events.record('Another lantern stage is unfinished.', 'Lantern', event_id=event_id)
        self.assertTrue(pending['pending'])
        pending_id = self.events.pending_stages()[0]['stage_id']
        self.assertIsNone(self.events.split_event(event_id, [first['stage_id'], pending_id]))
        self.assertIsNone(self.events.split_event(event_id, [first['stage_id'], second['stage_id']]))
        with patch.object(brain_events, 'append_ledger', side_effect=OSError('audit write interrupted')):
            with self.assertRaisesRegex(OSError, 'audit write interrupted'):
                self.events.split_event(event_id, [second['stage_id']])
        self.assertEqual(set(self.events.events()), {event_id})
        self.assertEqual({row['stage_id'] for row in self.events.stages(event_id)},
                         {first['stage_id'], second['stage_id']})
        self.assertEqual([row['stage_id'] for row in self.events.pending_stages()], [pending_id])

    def test_moving_the_last_stage_waits_for_an_interrupted_continuation(self):
        first = self.events.record('A blue lantern.', 'Lantern', from_experience=True)
        other = self.events.record('A harbour.', 'Harbour', from_experience=True)
        eid = first['event_id']
        with patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('disk busy')):
            draft = self.events.record('It turned green.', 'Lantern', event_id=eid)
        self.assertTrue(draft['pending'])
        self.assertFalse(self.events.move_stage(first['stage_id'], other['event_id']))
        self.assertFalse(self.memory.is_archived(first['memory_id']))
        self.events.dream_pass('startup')
        self.assertFalse(self.events.pending_stages())
        self.assertTrue(self.events.move_stage(first['stage_id'], other['event_id']))
        self.assertEqual([s['text'] for s in self.events.stages(eid)], ['It turned green.'])
        self.assertEqual(len(self.events.stages(other['event_id'])), 2)

    def test_old_emptied_owner_recovers_only_the_waiting_stage_after_unarchive(self):
        first = self.events.record('A blue lantern.', 'Lantern', from_experience=True)
        other = self.events.record('A harbour.', 'Harbour', from_experience=True)
        eid = first['event_id']
        with patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=OSError('disk busy')):
            self.events.record('It turned green.', 'Lantern', event_id=eid)
        # Reproduce a database saved before moving the last committed stage checked unfinished work.
        with patch.object(brain_events, 'has_unfinished_stages', return_value=False):
            self.assertTrue(self.events.move_stage(first['stage_id'], other['event_id']))
        self.events.dream_pass('startup')
        self.assertTrue(self.memory.is_archived(first['memory_id']))
        self.assertEqual(len(self.events.pending_stages()), 1)
        self.assertTrue(self.native.panel_unarchive(first['memory_id'])[0])
        self.events.dream_pass('startup')
        self.assertFalse(self.events.pending_stages())
        self.assertEqual(self.events.story.event(eid)['status'], 'open')
        self.assertEqual([s['text'] for s in self.events.stages(eid)], ['It turned green.'])
        self.assertEqual(len(self.events.stages(other['event_id'])), 2)

    def test_move_last_stage_archives_atomically_and_rolls_back_on_archive_failure(self):
        self.save('First part of the lantern walk.', 'Lantern walk')
        self.save('Second part of the lantern walk.', 'Lantern walk')
        event_id = next(iter(self.events.events()))
        old_key = self.events.events()[event_id]['memory_id']
        stages = self.events.stages(event_id)
        new_id = self.events.split_event(event_id, [stages[0]['stage_id']], 'Lantern start')
        self.assertIsNotNone(new_id)

        # Both ends are checked inside the transaction, even if a lock changed after selection.
        for key in (old_key, self.events.events()[new_id]['memory_id']):
            self.native.sidecar.set_locked(key, True)
            self.assertFalse(self.events.move_stage(stages[1]['stage_id'], new_id))
            self.native.sidecar.set_locked(key, False)

        self.save_sidecar({'kind': 'lan_edit', 'memory_id': old_key, 'time': '2099-01-01T00:00:00+00:00'})
        self.assertFalse(self.events.move_stage(stages[1]['stage_id'], new_id))
        self.assertEqual(self.events.stages(event_id)[0]['stage_id'], stages[1]['stage_id'])
        self.save_sidecar({'kind': 'lan_edit', 'memory_id': old_key, 'time': '2000-01-01T00:00:00+00:00'})

        # If archiving the emptied memory fails, the whole move transaction must roll back:
        # neither closing the source event nor leaving the old memory recallable under a closed event.
        with patch.object(brain_writer, 'apply_set_state', side_effect=RuntimeError('archive boom')):
            with self.assertRaisesRegex(RuntimeError, 'archive boom'):
                self.events.move_stage(stages[1]['stage_id'], new_id)
        self.assertEqual(self.events.events()[event_id]['status'], 'open')
        self.assertEqual(len(self.events.stages(event_id)), 1)
        self.assertTrue(self.memory.refresh_visibility(old_key))

        # On normal completion, the emptied event closes and the old memory is archived and unrecallable.
        self.assertTrue(self.events.move_stage(stages[1]['stage_id'], new_id))
        old_event = self.events.events()[event_id]
        self.assertEqual(old_event['status'], 'closed')
        self.assertEqual((old_event['closed_reason'], old_event['story']), ('emptied', ''))
        self.assertFalse(self.memory.refresh_visibility(old_key))
        self.assertTrue(self.memory.is_archived(old_key))
        hits = self.memory.search_candidates('lantern walk', 8)
        self.assertNotIn(old_key, [row['id'] for row in hits])

    def test_continuation_reports_pending_without_idle_dream_embedding(self):
        self.save('The rooftop telescope broke.', 'Telescope')
        text, state, _ = self.native.invoke('recall', {'query': 'telescope'})
        key = text.split('Memory ID: ')[1].split(' |')[0]
        text, state, _ = self.native.invoke('hold', {
            'title': 'Telescope', 'content': 'We repaired the lens.', 'link_to': key})
        self.assertEqual(state, '成功', text)
        self.assertIn('search index is pending', text)
        embed = Mock(return_value=[0.3] * 1024)
        self.memory.embedder = lambda: (lambda text: embed(text))
        for reason in ('startup', 'tidy'):
            self.events.dream_pass(reason)
        def vector_state():
            return self.memory._brain_read(lambda reader: reader.connection.execute(
                'SELECT vector_state FROM memories WHERE id=?', (key,)).fetchone()[0])

        embed.assert_not_called()
        self.assertEqual(vector_state(), 'pending')
        self.save('The train left just as it started snowing.', 'Train ride')
        self.assertEqual(vector_state(), 'ready')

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

