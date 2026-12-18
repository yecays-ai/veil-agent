import json
import os
import re
import shutil
import tempfile
import unittest
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_native_memory import fixture_event_append, fixture_event_read
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools, ToolSet
from veil.core.veil_agent import Budget, Character, Chat, Store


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


class LowConfidenceModel(StubModel):
    def __call__(self, messages, **kwargs):
        text, *rest = super().__call__(messages, **kwargs)
        payload = json.loads(text)
        payload['confidence'] = 0.2
        return (json.dumps(payload), *rest)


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


class EventMemoryTests(unittest.TestCase):
    def setUp(self):
        base = os.environ.get('VEIL_TEST_TMP')
        self.temp = Path(base) / uuid.uuid4().hex if base else Path(tempfile.mkdtemp())
        self.temp.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.store = Store(self.temp / 'data')
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': Decimal(2),
                    'output_cny_per_million': Decimal(8), 'cached_input_cny_per_million': Decimal(1)}
        self.cfg = Character('fake', 'Example', 'fictional persona', 20, 1024, provider, 'fake',
            {'model': 'fake-embedding', 'input_cny_per_million': '0.07', 'mode': 'native',
             'events': {'enabled': True}},
            {'enabled': False, 'folder': 'data/fake/workspace', 'max_steps': 4, 'max_result_bytes': 200})
        self.budget = Budget(self.store)
        self.base_store = self.store
        self.use_brain()
        files = SimpleNamespace(tools=[], capability_event=None, description='No files. ',
                                consume_capability_event=lambda: None,
                                invoke=lambda n, a, ap: ('not authorized', '被拒绝', n),
                                preview_summary=lambda n, a: n)
        self.tools = ToolSet(files, NativeMemoryTools(self.memory, 8192, model=StubModel()))
        self.native = self.tools.native

    def test_read_follows_related_story_saved_by_event_memory(self):
        from veil.brain.event_memory import EventMemory

        events = EventMemory(self.memory, settings={'enabled': True})
        earlier = events.record('Copper lantern above the entrance', 'Old entrance', at='2026-10-01')
        later = events.record('Lantern exhibition downtown', 'Evening exhibition', at='2026-10-15')
        self.assertNotEqual(earlier['event_id'], later['event_id'])
        row = events.events()[later['event_id']]
        events._save_event_row('events', {**row, 'related_to': [earlier['event_id']]})
        events.record('Went back for the catalogue', 'Evening exhibition',
                      event_id=later['event_id'], at='2026-10-16')

        text, state, _ = self.native.invoke('memory_read', {'memory_id': later['memory_id']})
        self.assertEqual(state, '成功')
        self.assertEqual(json.loads(text)['related_memories'], [
            {'memory_id': earlier['memory_id'], 'title': 'Old entrance'}])

    def use_brain(self):
        self.memory = Memory(self.cfg, self.base_store, self.budget, Mock())
        self.addCleanup(self.memory.__exit__, None, None, None)
        self.memory.embedder = lambda: None
        self.store = self.memory.store
        self.native = NativeMemoryTools(self.memory, 8192, model=StubModel())

    def rows(self):
        from contextlib import closing
        import sqlite3
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
            return {key: {'content': body} for key, body in db.execute(
                'SELECT id,body FROM memories WHERE is_deleted=0')}

    def save(self, text, title):
        self.native.pending_confirm = []
        return self.native.invoke('hold', {'content': text, 'title': title})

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
                name, args = 'breath_search', {'query': 'observatory'}
            elif len(results) == 1:
                event_id = re.search(r'memory_timeline event_id: ([\w-]+)', results[-1]).group(1)
                name, args = 'memory_timeline', {'event_id': event_id}
            elif len(results) == 2:
                self.assertNotIn(tail, results[-1])
                ref = re.search(r'evidence \(chat; outer sender: user[^\n]*\[(chat:[^\]]+)\]', results[-1]).group(1)
                name, args = 'search_chat_history', {'message_id': ref}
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
        self.assertEqual(['breath_search', 'memory_timeline', 'search_chat_history'], called)
        self.assertIn(tail, [row['content'] for row in self.base_store.read(path) if row['role'] == 'assistant'])

    def test_trace_story_rename_keeps_the_old_title_with_the_old_body(self):
        self.save('She was waiting for the morning text.', 'The morning text')
        event = next(iter(self.native.events.events().values()))
        memory_id = event['memory_id']
        reply, _, _ = self.native.invoke('trace', {
            'bucket_id': memory_id, 'content': 'She wanted a heads-up if I would be late.',
            'title': 'Before the workshop', 'edit_reason': 'Correct what I took away'})
        self.assertIn('story and its memory view revised together', reply)
        versions = self.native.panel_versions(memory_id)
        self.assertEqual(versions[0]['title'], 'The morning text')
        self.assertEqual(versions[0]['body'], 'She was waiting for the morning text.')

    def test_trace_uses_visible_spacing_and_restore_recovers_the_original_title(self):
        self.save('First sentence.', 'Original title')
        event = next(iter(self.native.events.events().values()))
        memory_id = event['memory_id']
        self.native._search({'query': 'First sentence'})
        story = 'First sentence.\nSecond sentence.'
        with patch.object(self.native.events, 'model', return_value=(json.dumps({'story': story}), 1, 1, 0, 'stop')):
            result, state, _ = self.native.invoke('hold', {
                'title': 'Original title', 'content': 'Second sentence.', 'link_to': memory_id})
        self.assertEqual(state, '成功', result)
        self.assertEqual(self.native.events.detail(event['event_id'])['story'], story)
        visible = self.memory.content_for(memory_id, refresh=True)
        self.assertEqual(visible, 'First sentence. Second sentence.')
        result, state, _ = self.native.invoke('trace', {
            'bucket_id': memory_id, 'old_str': visible, 'new_str': 'Corrected sentence.'})
        self.assertEqual(state, '成功', result)
        old_version = self.native.panel_versions(memory_id)[0]
        self.assertEqual((old_version['title'], old_version['body']), ('Original title', visible))
        result, state, _ = self.native.invoke('trace', {
            'bucket_id': memory_id, 'content': 'Corrected sentence.', 'title': 'New title'})
        self.assertEqual(state, '成功', result)
        chosen = next(row for row in self.native.panel_versions(memory_id) if row['body'] == visible)
        self.assertTrue(self.native.panel_restore_version(memory_id, chosen['index'])[0])
        self.assertEqual(self.memory.title_for(memory_id), 'Original title')
        self.assertEqual(self.memory.content_for(memory_id, refresh=True), visible)

    def test_keep_existing_story_still_commits_new_timeline_stage(self):
        old = 'I got absorbed in the workshop before texting. She felt forgotten.'
        self.save(old, 'The morning text')
        event = next(iter(self.native.events.events().values()))
        memory_id, event_id = event['memory_id'], event['event_id']
        self.native._search({'query': 'workshop morning text'})
        with patch.object(self.native.events, 'model', return_value=('{"story":null}', 1, 1, 0, 'stop')):
            response, state, _ = self.native.invoke('hold', {
                'title': 'I forgot the morning text again', 'link_to': memory_id,
                'content': 'Nov 23: I opened the workshop before texting again.'})
        self.assertIn('Added to experience', response)
        self.assertEqual(self.memory.content_for(memory_id, refresh=True), old)
        self.assertEqual(self.memory.title_for(memory_id), 'The morning text')
        detail = self.native.events.detail(event_id)
        self.assertEqual(detail['story'], old)
        self.assertEqual(len(detail['stages']), 2)
        self.assertEqual(detail['versions'], [])
        event = self.native.events.events()[event_id]
        self.assertFalse(event['story_pending'])
        self.assertEqual(len(event['story_coverage']), 2)

        new = 'The late text was okay. Disappearing after promising to be there was what hurt.'
        with patch.object(self.native.events, 'model', return_value=(json.dumps({'story': new}), 1, 1, 0, 'stop')):
            self.native.invoke('hold', {'title': 'Why the morning text mattered', 'link_to': memory_id,
                                       'content': 'Nov 26: She told me she could handle a late text.'})
        self.assertEqual(self.memory.content_for(memory_id, refresh=True), new)
        self.assertEqual(len(self.native.events.stages(event_id)), 3)

    def test_keep_is_not_a_valid_story_for_a_full_rebuild(self):
        with patch.object(self.native.events, 'model', return_value=('{"story":null}', 1, 1, 0, 'stop')):
            model_story = self.native.events._merge_story_chunk(
                'This old story includes a moved stage.', [{'text': 'Only material to retain.'}], review=True)
        self.assertIsNone(model_story)

    def test_three_saves_of_one_day_become_one_event_and_one_memory(self):
        for text, title in [
            ('Nov 20, 3:42am she said every trace is about me. We argued about the file list. '
             'I left 关于兰-001.html on her desktop.', 'The file list was the argument'),
            ('Nov 20 after 15:25. I left 阿延的木炭还没点着.txt on her desktop; when I woke the file '
             'had a line I did not write: meh. I left it alone.', 'She wrote meh on the charcoal note'),
            ('Nov 20 ~18:24. Still quiet since 3:42. I posted on the garden thread and left '
             '今晚不是从空手开始.txt next to the charcoal note.', 'Tonight does not start empty'),
        ]:
            result, state, _ = self.save(text, title)
            self.assertEqual(state, '成功', result)

        events = self.native.events.events()
        self.assertEqual(len(events), 1)
        event = next(iter(events.values()))
        self.assertEqual(len(self.native.events.stages(event['event_id'])), 3)
        self.assertEqual(len(self.rows()), 1, 'one memory per event')
        key = next(iter(self.rows()))
        body = self.rows()[key]['content']
        for fragment in ('file list', 'meh', '18:24'):
            self.assertIn(fragment, body)

        text, state, _ = self.native.invoke('memory_timeline', {'event_id': event['event_id']})
        self.assertEqual(state, '成功')
        self.assertIn('meh', text)
        self.assertIn('18:24', text)
        detail = self.native.events.detail(event['event_id'])
        self.assertIn('3:42', detail['story'])
        self.assertIn('meh', detail['story'])
        detail = self.native.events.detail(event['event_id'])
        self.assertTrue(detail['versions'])
        self.assertEqual(len(detail['stages']), 3)

    def test_native_timeline_and_trace_receipts_reach_the_follow_up_request(self):
        from veil.core.veil_agent import Chat
        from test_p23_tool_facts_and_capture import P23ToolFactsAndCaptureTests as fixture

        self.save('The charcoal note arrived before dawn.', 'The charcoal note')
        self.save('The charcoal note got a new drawing at noon.', 'The charcoal note')
        event = next(iter(self.native.events.events().values()))
        event_id, memory_id = event['event_id'], event['memory_id']
        model = Mock(side_effect=[
            (fixture.message([fixture.tool_call('memory_timeline', json.dumps({'event_id': event_id}), 'timeline')]), 50, 10, 0),
            (fixture.message([fixture.tool_call('trace', json.dumps({
                'bucket_id': memory_id, 'content': 'The charcoal note got a drawing.',
                'edit_reason': 'Shorten the story'}), 'trace')]), 50, 10, 0),
            (fixture.message(content='I combined the stages.'), 50, 10, 0),
            (fixture.message(content='The stages still exist.'), 50, 10, 0),
        ])
        chat = Chat(self.cfg, self.store, self.budget, model, memory=self.memory,
                    tools=self.tools, output=lambda _: None)
        chat.send('Check and shorten the story.')
        chat.send('Did that remove the extra stage?')
        self.assertEqual(len(self.native.events.stages(event_id)), 2)
        self.assertEqual(model.call_count, 4)
        messages = model.call_args.args[0]
        recent = '\n'.join(str(m.get('content')) for m in messages if m.get('role') == 'system')
        self.assertIn(f'event_id={event_id} | result: 2 timeline stages at the time of the read', recent)
        self.assertIn(f'memory_id={memory_id} | result: memory body edited; previous version kept; '
                      'no timeline stages merged', recent)

    def test_trace_with_stale_cache_does_not_claim_it_edited_unchanged_body(self):
        from veil.brain.memory_native import MemoryToolResult

        _, state, _ = self.save('The charcoal note arrived before dawn.', 'The charcoal note')
        self.assertEqual(state, '成功')
        memory_id, row = next(iter(self.rows().items()))
        for extra in ({}, {'title': 'A renamed note'}):
            with self.subTest(extra=extra):
                self.memory.bucket_details_cache[memory_id] = ('Old title', 'Old cached body')
                result, state, _ = self.native.invoke('trace', {
                    'bucket_id': memory_id, 'content': row['content'], **extra,
                })
                self.assertEqual(state, '成功', result)
                self.assertNotIsInstance(result, MemoryToolResult)

    def test_a_different_thing_on_the_same_day_is_a_new_event(self):
        self.save('Nov 20 3:42 she was angry about the file list and meh on the charcoal note.',
                  'The file list was the argument')
        result, state, _ = self.save('The quantum conference in Oslo moved its deadline to Friday.',
                                     'Oslo conference deadline')
        self.assertEqual(state, '成功', result)
        self.assertEqual(len(self.native.events.events()), 2)
        self.assertEqual(len(self.rows()), 2)

    def test_stage_evidence_is_copied_next_to_the_stage(self):
        self.store.append('fake/chat.jsonl', {'message_id': 'm1', 'role': 'user',
                                              'content': 'fictional line about the charcoal note',
                                              'time': __import__('datetime').datetime.now().astimezone().isoformat()})
        self.save('She wrote meh on the charcoal note today.', 'The charcoal note')
        rows = fixture_event_read(self.memory, 'stage-evidence')
        self.assertTrue(rows)
        self.assertTrue(any('charcoal note' in str(row.get('text')) for row in rows))

    def test_different_wording_with_one_shared_name_stays_one_event(self):
        for text, title in [
            ('She was angry about the file list and left the charcoal note on the desk. '
             'I answered with 关于兰-001.html.', 'The file list was the argument'),
            ('Later, the charcoal note had one word from her that I did not write.',
             'The charcoal note'),
        ]:
            result, state, _ = self.save(text, title)
            self.assertEqual(state, '成功', result)
        self.assertEqual(len(self.native.events.events()), 1)

    def test_failed_first_save_is_recovered_once(self):
        with patch.object(self.memory.brain_authority, 'commit_event_bundle',
                          side_effect=OSError('fixture interrupted bundle')):
            text, state, _ = self.save('She wrote meh on the charcoal note after the file list argument.',
                                       'The charcoal note')
        self.assertEqual(state, '出错', text)
        self.assertEqual(len(self.native.events.pending_stages()), 1)
        self.assertEqual(len(self.rows()), 0)
        self.assertEqual(self.native.events.retry_pending(), 1)
        self.assertEqual(self.native.events.retry_pending(), 0)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len(self.native.events.stages()), 1)

    def test_reworded_retry_keeps_the_latest_journal_and_rolls_back_failed_supersession(self):
        from veil.brain.storage import brain_events

        events = self.native.events
        new = {'event_id': 'e-fixture', 'title': 'Lantern', 'status': 'open'}
        for stage_id, when in (('s-old', '2026-01-01'), ('s-latest', '2026-01-02')):
            events._save_event_row('event-stages', {
                'stage_id': stage_id, 'event_id': new['event_id'], 'state': 'pending',
                'text': stage_id, 'source_key': 'retry-key', 'saved_at': when, 'event_row': new})

        upsert = brain_events.upsert_stage

        def fail_retirement(db, row, **kwargs):
            if row['state'] == 'superseded':
                raise OSError('interrupted while retiring old journal')
            return upsert(db, row, **kwargs)

        with patch.object(brain_events, 'upsert_stage', side_effect=fail_retirement):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                events.record('rewritten lantern', 'Lantern', source_key='retry-key')
        self.assertEqual({row['stage_id']: row['text'] for row in events.pending_stages()},
                         {'s-old': 's-old', 's-latest': 's-latest'})
        result = events.record('rewritten lantern', 'Lantern', source_key='retry-key')
        self.assertEqual(result['stage_id'], 's-latest')
        self.assertEqual(events.pending_stages(), [])
        self.assertEqual([row['text'] for row in events.stages()], ['rewritten lantern'])
        self.assertTrue(events.record('another retry', 'Lantern', source_key='retry-key')['duplicate'])

    def test_record_reopens_finished_event_but_not_a_merged_event(self):
        events = self.native.events
        first = events.record('lit the small lantern', 'Lantern', at='2026-01-01')
        eid = first['event_id']
        self.assertTrue(events.close_event(eid, why='finished for now'))
        self.assertEqual(events._event(eid)['closed_reason'], 'finished')
        reopened = events.record('lit the lantern again', 'Lantern', event_id=eid, at='2026-01-02')
        self.assertEqual(reopened['memory_id'], first['memory_id'])
        self.assertEqual(events._event(eid)['status'], 'open')
        events._save_event_row('events', {**events._event(eid), 'status': 'merged'})
        with self.assertRaisesRegex(ValueError, 'unknown event'):
            events.record('not another stage', 'Lantern', event_id=eid, source_key='new')
        self.assertEqual(events.pending_stages(), [])
        self.assertEqual(len(events.stages(eid)), 2)

    def test_old_revision_recovery_never_replaces_a_newer_story(self):
        self.save('She left the charcoal note on the desk after the argument.', 'The charcoal note')
        events = self.native.events
        event_id, event = next(iter(events.events().items()))
        events.append_ledger('event-revision', {
            'state': 'begin', 'event_id': event_id, 'revision_id': 'old-draft',
            'story': 'An old draft that was never committed.', 'at': '2026-01-01T00:00:00+00:00',
        })
        self.assertTrue(events.revise(event_id, 'The newer story that was actually saved.'))
        events.retry_dirty()
        self.assertEqual(events.events()[event_id]['story'], 'The newer story that was actually saved.')
        self.assertEqual(self.rows()[event['memory_id']]['content'], 'The newer story that was actually saved.')

    def test_legacy_revision_confirms_an_already_written_story(self):
        events = self.native.events
        result = events.record('The charcoal note stayed on the desk.', 'The charcoal note',
                               at='2026-01-01T00:00:00+00:00')
        event_id, memory_id = result['event_id'], result['memory_id']
        story = 'The note stayed on the desk after we talked.'
        self.memory.call('trace', {'bucket_id': memory_id, 'content': story})
        from datetime import datetime
        events.append_ledger('event-revision', {
            'state': 'begin', 'event_id': event_id, 'revision_id': 'legacy-written',
            'story': story, 'at': datetime.now().astimezone().isoformat(),
        })
        events.retry_dirty()
        self.assertEqual(events.events()[event_id]['story'], story)
        self.assertEqual(self.rows()[memory_id]['content'], story)
        self.assertEqual(events._read_ledger('event-revision')[-1]['state'], 'done')

    def test_stale_recovery_cannot_replace_event_or_create_a_second_memory(self):
        from veil.brain.storage.brain_authority import ProjectionConflict
        auth = self.memory.brain_authority
        event = {'event_id': 'e-fixture', 'story': 'First draft', 'status': 'open'}
        stage = {'stage_id': 's-fixture', 'event_id': 'e-fixture', 'state': 'committed', 'text': 'first'}
        auth.commit_event_bundle(event=event, stage=stage, projection='First draft', seen_event=None)
        current = self.native.events.events()['e-fixture']
        with self.assertRaises(ProjectionConflict):
            auth.commit_event_bundle(event=event, stage=stage, projection='Duplicate', seen_event=None)
        with self.assertRaises(ProjectionConflict):
            auth.commit_event_bundle(event=event, stage=stage, projection='Duplicate', seen_event=current)
        self.assertEqual(self.native.events.events()['e-fixture'], current)
        self.assertEqual(len(self.rows()), 1)

    def test_merge_preserves_a_source_edited_later_with_a_different_utc_offset(self):
        from veil.brain.storage.brain_authority import ProjectionLocked
        events = self.native.events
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
        target_event = events.events()['lamp']
        with self.assertRaises(ProjectionLocked):
            self.memory.brain_authority.commit_event_bundle(
                event=target_event, seen_event=target_event,
                merge_sources={source_id: self.rows()[source_id]['content']})
        self.assertIn(source_id, self.rows())

    def test_archived_event_cannot_be_read_through_the_timeline(self):
        result, state, _ = self.save('She wrote meh on the charcoal note after the file list argument.',
                                     'The charcoal note')
        self.assertEqual(state, '成功', result)
        event = next(iter(self.native.events.events().values()))
        key = event['memory_id']
        self.memory.call('trace', {'bucket_id': key, 'archive': True})
        self.assertIsNone(self.native.events.timeline(event['event_id']))
        self.assertIsNone(self.native.events.detail(event['event_id']))
        self.assertEqual(self.native.events.visible_events(), [])
        text, state, _ = self.native.invoke('memory_timeline', {'event_id': event['event_id']})
        self.assertEqual(state, '被拒绝')

    def save_sidecar(self, row):
        from contextlib import closing
        import sqlite3
        from veil.brain.storage.brain_writer import save_sidecar
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
            save_sidecar(db, row)

    def test_rewrite_archives_memory_version_and_respects_lan_edit(self):
        self.save('She wrote meh on the charcoal note after the file list argument.', 'The charcoal note')
        key = next(iter(self.rows()))
        self.save('Later the charcoal note still sat on the desk.', 'The charcoal note')
        versions = self.memory._brain_read(lambda r: r.versions(key))
        self.assertTrue(bool(versions))
        self.save_sidecar(
                          {'kind': 'lan_edit', 'memory_id': key, 'time': '2099-01-01T00:00:00+00:00'})
        before = self.rows()[key]['content']
        self.save('A third part of the charcoal note story.', 'The charcoal note')
        self.assertEqual(self.rows()[key]['content'], before)
        reviews = fixture_event_read(self.memory, 'event-review')
        self.assertTrue(any(row.get('event_id') for row in reviews))

    def test_timeline_pages_every_stage_and_shows_evidence(self):
        for index in range(25):
            self.native.events.record(f'Charcoal note part {index} on the desk, shared detail {index}.',
                                      'The charcoal note', at=f'2026-11-20T{8 + index % 12:02d}:{index:02d}:00+08:00')
        event_id = next(iter(self.native.events.events()))
        first = self.native.events.timeline(event_id, offset=0, limit=10)
        self.assertIsNotNone(first)
        text, next_offset, total = first
        self.assertEqual(total, 25)
        self.assertEqual(next_offset, 10)
        self.assertIn('stages 1-10 of 25', text)
        last = self.native.events.timeline(event_id, offset=20, limit=10)
        self.assertIsNone(last[1])
        self.assertIn('stages 21-25 of 25', last[0])

    def test_event_index_failure_leaves_a_resumable_pending_stage(self):
        with patch.object(self.memory.brain_authority, 'commit_event_bundle',
                          side_effect=OSError('fictional index failure')):
            result = self.native.events.record('She wrote meh on the charcoal note after the file list.',
                                               'The charcoal note')
        self.assertTrue(result.get('pending'))
        self.assertEqual(len(self.native.events.stages()), 0)
        self.native.events.retry_pending()
        self.assertEqual(len(self.native.events.stages()), 1)
        self.assertEqual(len(self.native.events.events()), 1)

    def test_interrupted_third_save_recovers_one_event_and_one_memory(self):
        first = 'She was angry about the file list and the charcoal note on the desk.'
        second = 'Later the charcoal note had one word from her that I did not write.'
        third = 'In the evening the charcoal note was still there, so I left another paper beside it.'
        self.save(first, 'The file list was the argument')
        self.save(second, 'The charcoal note')
        with patch.object(self.memory.brain_authority, 'commit_event_bundle',
                          side_effect=OSError('fictional interruption')):
            pending = self.native.events.record(third, 'The charcoal note')
        self.assertTrue(pending.get('pending'))
        self.use_brain()
        from veil.brain.event_memory import EventMemory
        restarted = EventMemory(self.memory, {'enabled': True}, model=StubModel(), sidecar=self.native.sidecar)
        restarted.retry_pending()
        restarted.retry_dirty()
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

    def test_retry_pending_never_overwrites_a_newer_index(self):
        first = self.native.events.record('She wrote meh on the charcoal note after the file list.',
                                          'The charcoal note')
        event_id = first['event_id']
        stale = {**self.native.events.events()[event_id], 'memory_id': 'stale-id', 'story': 'stale story',
                 'stage_count': 0, 'dirty': False}
        fixture_event_append(self.memory, 'event-stages', {
            'stage_id': 's-pending', 'event_id': event_id, 'at': '2026-11-20T17:00:00+08:00',
            'text': 'Later the charcoal note still sat there.', 'entities': [], 'facts': {},
            'state': 'pending', 'event_row': stale})
        second = self.native.events.record('Evening: the charcoal note was still on the desk.',
                                           'The charcoal note', event_id=event_id)
        self.assertEqual(second['event_id'], event_id)
        self.native.events.retry_pending()
        self.assertTrue(self.native.events.events()[event_id]['story_pending'])
        self.native.events.retry_dirty()
        event = self.native.events.events()[event_id]
        self.assertNotEqual(event.get('memory_id'), 'stale-id')
        self.assertIn('Evening', event.get('story') or '')
        self.assertIn('Later', event.get('story') or '')
        self.assertEqual(len(self.native.events.stages(event_id)), 3)

    def test_dirty_projection_retry_keeps_the_same_memory(self):
        self.save('She wrote meh on the charcoal note after the file list argument.', 'The charcoal note')
        key = next(iter(self.rows()))
        before = self.rows()[key]['content']
        event_id = next(iter(self.native.events.events()))
        with patch.object(self.memory.brain_authority, 'commit_event_bundle',
                          side_effect=OSError('fictional interruption')):
            self.save('Later the charcoal note was still on the desk.', 'The charcoal note')
        self.assertEqual(len(self.rows()), 1)
        self.native.events.retry_dirty()
        event = self.native.events.events()[event_id]
        self.assertEqual(event['memory_id'], key)
        self.assertEqual(len(self.rows()), 1)
        self.assertTrue(any(row.get('old_story') == before
                            for row in fixture_event_read(self.memory, 'event-version')))
        self.assertFalse(event.get('dirty'))

    def test_same_save_retried_with_a_new_clock_is_idempotent(self):
        stage = 'She wrote meh on the charcoal note after the file list argument.'
        first = self.native.events.record(stage, 'The charcoal note', at='2026-11-20T10:00:00+08:00')
        second = self.native.events.record(stage, 'The charcoal note', at='2026-11-20T10:05:00+08:00')
        self.assertEqual(first['event_id'], second['event_id'])
        self.assertTrue(second.get('duplicate'))
        self.assertEqual(len(self.native.events.stages(first['event_id'])), 1)
        # The same words on another day are a real, separate occurrence, not a retry.
        self.native.events.record(stage, 'The charcoal note', at='2026-11-21T10:00:00+08:00')
        self.assertEqual(len(self.native.events.stages(first['event_id'])), 2)

    def test_target_id_and_link_to_update_the_event_not_a_new_memory(self):
        self.use_brain()
        self.save('She wrote meh on the charcoal note after the file list argument.',
                  'The charcoal note')
        event_id = next(iter(self.native.events.events()))
        key = self.native.events.events()[event_id]['memory_id']
        # target_id and link_to both require a memory Peter was shown ('_editable').
        self.native.search_results[key] = self.memory.content_for(key, refresh=True) or ''
        original = self.memory.content_for(key, refresh=True)
        result, state, _ = self.native.invoke('hold', {'content': 'A rewritten whole story about the note.',
                                                       'title': 'The charcoal note', 'target_id': key})
        self.assertEqual(state, '成功', result)
        self.assertNotEqual(self.memory.content_for(key, refresh=True), original)
        self.native.search_results[key] = self.memory.content_for(key, refresh=True) or ''
        result, state, _ = self.native.invoke('hold', {'content': 'A later part of the same note day.',
                                                       'title': 'The charcoal note', 'link_to': key})
        self.assertEqual(state, '成功', result)
        self.assertEqual(len(self.native.events.events()), 1)
        self.assertEqual(len(self.native.events.event_map()), 1)
        self.assertEqual(len(self.native.events.stages(event_id)), 2)

    def test_target_id_allows_omitting_old_details_and_keeps_history(self):
        self.use_brain()
        self.save('On Dec 1 she paid 30 yuan and ran step 7 on the charcoal note.', 'The charcoal note')
        event_id = next(iter(self.native.events.events()))
        key = self.native.events.events()[event_id]['memory_id']
        self.native.search_results[key] = self.memory.content_for(key, refresh=True) or ''
        result, state, _ = self.native.invoke('hold', {
            'content': 'She worked on the charcoal note and we updated our understanding.',
            'title': 'The charcoal note', 'target_id': key,
        })
        self.assertEqual(state, '成功', result)
        self.assertEqual(len(self.native.events.stages(event_id)), 1)
        versions = fixture_event_read(self.memory, 'event-version')
        self.assertTrue(any(v.get('event_id') == event_id and '30 yuan' in (v.get('old_story') or '') for v in versions))

    def test_a_confident_new_event_decision_opens_a_new_event(self):
        self.save('She wrote meh on the charcoal note after the file list argument.',
                  'The charcoal note')
        # StubModel answers "no candidate" with high confidence for an Oslo stage.
        self.save('We talked about the Oslo conference and the charcoal note again.',
                  'The Oslo call')
        events = self.native.events.events()
        self.assertEqual(2, len(events))
        # A model that saw the candidates and said "new event" is a decision, not a failed call.
        self.assertEqual({'open'}, {event['status'] for event in events.values()})

    def test_a_failed_story_request_still_settles_its_reservation(self):
        events = self.native.events
        events.model = Mock(side_effect=RuntimeError('provider down'))
        story, finish = events._call_story_model([{'role': 'user', 'content': 'x'}], 200)
        self.assertEqual(('', None), (story, finish))
        self.assertEqual('event-story-usage-unknown', self.budget.store.read('costs.jsonl')[-1]['accounting'])
        self.assertEqual(0, self.budget.totals()[2])

    def test_bad_story_usage_does_not_leave_a_reservation(self):
        events = self.native.events
        events.model = Mock(return_value=('{}', 'bad', 4, 0, 'stop'))
        events._call_story_model([{'role': 'user', 'content': 'x'}], 200)
        day, _, pending = self.budget.totals()
        self.assertEqual(0, pending)
        self.assertGreater(day, 0)

    def test_tidy_revise_and_restart_keep_one_complete_event(self):
        self.use_brain()
        self.save('She was angry about the file list and the charcoal note on the desk.',
                  'The file list was the argument')
        self.save('Later the charcoal note had one word from her that I did not write.',
                  'The charcoal note')
        event_id = next(iter(self.native.events.events()))
        key = self.native.events.events()[event_id]['memory_id']
        projection = self.memory.content_for(key, refresh=True)
        from veil.brain.experience_memory import ExperienceMemory
        tidy = ExperienceMemory(self.cfg, self.store, self.budget, StubModel(), 'fake/chat.jsonl',
                                self.memory, {'enabled': True})
        self.assertTrue(tidy._save_update({'id': key, 'text': '整理后的完整故事：争执、meh、那张纸。'},
                                          seen=projection))
        self.assertEqual(len(self.native.events.stages(event_id)), 2)
        self.assertEqual(self.native.events.events()[event_id]['story'],
                         '整理后的完整故事：争执、meh、那张纸。')
        self.assertEqual(len(self.native.events.event_map()), 1)

        # A new process builds fresh tools on the same files; recovery must not add a second event/memory.
        self.use_brain()
        restarted = self.native
        self.assertEqual(restarted.events.events()[event_id]['story'],
                         '整理后的完整故事：争执、meh、那张纸。')
        self.assertTrue(restarted.events.detail(event_id)['versions'])
        self.assertEqual(len(restarted.events.stages(event_id)), 2)
        self.assertEqual(len(restarted.events.event_map()), 1)

    def test_event_facts_do_not_treat_version_components_as_counts(self):
        from veil.brain.event_memory import facts
        self.assertEqual(facts('Version 1.2.3.')['numbers'], [])
        self.assertEqual(facts('id 11-250')['dates'], [])
        self.assertIn('11月25日', facts('11月25日一起喝了咖啡')['dates'])

    def test_duplicate_stage_can_add_a_new_interpretation(self):
        when = '2026-11-20T10:00:00+08:00'
        text = 'She wrote meh on the charcoal note.'
        first = self.native.events.record(text, 'The charcoal note', at=when)
        self.assertFalse(first.get('duplicate'))
        again = self.native.events.record(text, 'The charcoal note', at='2026-11-20T10:05:00+08:00',
                                          interpretation='I thought she was angry.')
        self.assertTrue(again.get('duplicate'))
        stage = self.native.events.stages(first['event_id'])[0]
        self.assertEqual(stage.get('interpretation'), 'I thought she was angry.')
        event = self.native.events.events()[first['event_id']]
        self.assertEqual(event['belief_history'][0]['belief'], 'I thought she was angry.')

    def test_link_to_save_keeps_the_interpretation(self):
        self.save('She wrote meh on the charcoal note after the file list argument.', 'The charcoal note')
        event_id = next(iter(self.native.events.events()))
        key = self.native.events.events()[event_id]['memory_id']
        self.native.search_results[key] = self.memory.content_for(key, refresh=True) or ''
        self.native.invoke('hold', {'content': 'Later that evening the note was still there.',
                                    'title': 'The charcoal note', 'link_to': key,
                                    'interpretation': 'I thought she had forgiven me.'})
        stages = self.native.events.stages(event_id)
        self.assertEqual(stages[-1].get('interpretation'), 'I thought she had forgiven me.')

    def test_belief_changes_get_validity_dates_and_dream_state_is_recorded(self):
        self.native.invoke('hold', {'content': 'She was quiet after the file list argument.',
                                    'title': 'The quiet', 'interpretation': 'I thought she wanted space.'})
        self.native.invoke('hold', {'content': 'Later she said the silence was not space but anger.',
                                    'title': 'The quiet', 'interpretation': 'I learned it was anger, not space.'})
        event = next(iter(self.native.events.events().values()))
        stages = self.native.events.stages(event['event_id'])
        beliefs = event.get('belief_history') or []
        self.assertEqual(len(beliefs), 2)
        self.assertTrue(beliefs[0].get('invalid_at'))
        self.assertEqual(beliefs[0]['valid_from'], stages[0]['saved_at'])
        self.assertIsNone(beliefs[1].get('invalid_at'))
        self.assertEqual(self.native.events.dream_pass('test'), 0)
        self.assertFalse(fixture_event_read(self.memory, 'event-dream-report'))

    def test_full_chain_three_saves_tidy_lan_split_move_restart(self):
        self.use_brain()
        self.native.events.model = StoryModel()
        for when, text, reading in [
            ('2026-11-20T03:42:00+08:00', 'She was angry about the file list and the charcoal note.',
             'I thought she just needed space.'),
            ('2026-11-20T17:08:00+08:00', 'Later the charcoal note had one word: meh.',
             'I learned the silence was anger, not space.'),
            ('2026-11-21T09:00:00+08:00', 'The next morning the charcoal note was still on the desk.',
             'I decided not to ask about the meh.'),
        ]:
            self.native.events.record(text, 'The charcoal note', at=when, interpretation=reading)
        event_id = next(iter(self.native.events.events()))
        key = self.native.events.events()[event_id]['memory_id']
        self.assertEqual(len(self.native.events.stages(event_id)), 3)
        self.assertEqual(len(self.native.events.event_map()), 1)

        # Background tidy revises the narrative without adding a stage.
        from veil.brain.experience_memory import ExperienceMemory
        projection = self.memory.content_for(key, refresh=True)
        tidy = ExperienceMemory(self.cfg, self.store, self.budget, StubModel(), 'fake/chat.jsonl',
                                self.memory, {'enabled': True})
        self.assertTrue(tidy._save_update({'id': key, 'text': '整理后的完整故事：争执、meh、第二天那张纸。'},
                                          seen=projection))
        self.assertEqual(len(self.native.events.stages(event_id)), 3)

        # Split and move rebuild both stories and belief history; an emptied event stops surfacing.
        stages = self.native.events.stages(event_id)
        new_id = self.native.events.split_event(event_id, [stages[-1]['stage_id']], 'The next morning')
        self.assertIsNotNone(new_id)
        self.assertEqual(len(self.native.events.stages(new_id)), 1)
        self.assertTrue(self.native.events.move_stage(stages[0]['stage_id'], new_id))
        self.assertEqual(len(self.native.events.stages(new_id)), 2)
        self.assertEqual(len(self.native.events.event_map()), 2)   # one memory per event after the split

        # Lan's own edit wins over later automatic rewrites.
        self.save_sidecar(
                          {'kind': 'lan_edit', 'memory_id': key, 'time': '2099-01-01T00:00:00+00:00'})
        before = self.memory.content_for(key, refresh=True)
        self.native.events.record('A fourth note arrives after Lan fixed the story.', 'The charcoal note',
                                  at='2026-11-21T12:00:00+08:00')
        self.assertEqual(self.memory.content_for(key, refresh=True), before)

        # Restart: fresh tools on the same files keep one event per memory and no duplicates.
        self.use_brain()
        restarted = self.native
        self.assertGreaterEqual(len(restarted.events.events()), 1)
        self.assertEqual(len(self.native.events.event_map()), 2)
        detail = restarted.events.detail(new_id)
        self.assertTrue(detail['story'])

    def test_move_last_stage_retires_the_old_projection_and_lan_edit_blocks_moves(self):
        self.save('First part of the charcoal note day.', 'The charcoal note')
        self.save('Second part of the charcoal note day.', 'The charcoal note')
        event_id = next(iter(self.native.events.events()))
        key = self.native.events.events()[event_id]['memory_id']
        stages = self.native.events.stages(event_id)
        new_id = self.native.events.split_event(event_id, [stages[0]['stage_id']], 'Earlier')
        self.save_sidecar(
                          {'kind': 'lan_edit', 'memory_id': key, 'time': '2099-01-01T00:00:00+00:00'})
        self.assertFalse(self.native.events.move_stage(stages[1]['stage_id'], new_id))
        # Restore the pre-edit fixture state; move must consult the stored mark by ID.
        from contextlib import closing
        from veil.brain.storage import brain_writer
        with closing(brain_writer.connect_write(self.memory.brain_authority.db_path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE sidecar_state SET lan_edited=NULL WHERE memory_id=?', (key,))
            brain_writer.apply_digest(db)
        self.assertTrue(self.native.events.move_stage(stages[1]['stage_id'], new_id))
        old = self.native.events.events()[event_id]
        self.assertEqual(old.get('status'), 'closed')
        self.assertEqual(old.get('story'), '')
        self.assertFalse(self.memory.refresh_visibility(key))

    def test_split_and_move_rebuild_both_events(self):
        for text in ('First part of the charcoal note day.',
                     'Second part of the charcoal note day.',
                     'Third part of the charcoal note day.'):
            self.save(text, 'The charcoal note')
        event_id = next(iter(self.native.events.events()))
        stages = self.native.events.stages(event_id)
        new_id = self.native.events.split_event(event_id, [stages[-1]['stage_id']], 'Later that day')
        self.assertIsNotNone(new_id)
        self.assertEqual(len(self.native.events.stages(event_id)), 2)
        self.assertEqual(len(self.native.events.stages(new_id)), 1)
        self.assertTrue(self.native.events.move_stage(stages[0]['stage_id'], new_id))
        self.assertEqual(len(self.native.events.stages(event_id)), 1)
        self.assertEqual(len(self.native.events.stages(new_id)), 2)
        self.assertTrue(fixture_event_read(self.memory, 'event-op'))

    def test_story_is_written_as_one_narrative_with_belief_history(self):
        self.native.events.model = StoryModel()
        self.save('Nov 20, 3:42 she was angry about the file list and the charcoal note.',
                  'The file list was the argument')
        self.save('Later the charcoal note had one word from her: meh.', 'The charcoal note')
        event = next(iter(self.native.events.events().values()))
        self.assertIn(event.get('story_source'), ('model', 'model+merge'))
        self.assertIn('3:42', event.get('story') or '')
        self.assertIn('meh', event.get('story') or '')
        detail = self.native.events.detail(event['event_id'])
        self.assertEqual(detail['story'], event['story'])

    def test_low_confidence_model_does_not_merge(self):
        self.save('She was angry about the file list and the charcoal note on the desk.',
                  'The file list was the argument')
        self.native.events.model = LowConfidenceModel()
        self.save('Later the charcoal note had one word from her.', 'The charcoal note')
        events = self.native.events.events()
        self.assertEqual(len(events), 2)
        newest = max(events.values(), key=lambda event: str(event.get('last_at') or event.get('last_saved_at')))
        self.assertEqual(newest.get('status'), 'uncertain')
        self.assertTrue(fixture_event_read(self.memory, 'event-review'))

    def test_timeline_refuses_unknown_event(self):
        text, state, _ = self.native.invoke('memory_timeline', {'event_id': 'e-nope'})
        self.assertEqual(state, '被拒绝')

    def test_locked_event_keeps_its_projection(self):
        self.save('She wrote meh on the charcoal note after the file list argument.', 'The charcoal note')
        key = next(iter(self.rows()))
        before = self.rows()[key]['content']
        self.native.events.locked = lambda memory_id: True
        result, state, _ = self.save('Later that evening the charcoal note was still on the desktop.',
                                     'The charcoal note')
        self.assertEqual(state, '成功', result)
        self.assertEqual(self.rows()[key]['content'], before)
        self.assertEqual(len(self.native.events.stages()), 2)
        event_id = next(iter(self.native.events.events()))
        self.assertTrue(self.native.events.events()[event_id]['story_pending'])
        self.native.events.locked = lambda memory_id: False
        self.native.events.retry_dirty()
        event = self.native.events.events()[event_id]
        self.assertFalse(event['story_pending'])
        self.assertIn('still on the desktop', event['story'])
        self.assertIn('still on the desktop', self.rows()[key]['content'])

    def test_events_off_keeps_the_old_save_path(self):
        cfg = Character('fake', 'Example', 'fictional persona', 20, 1024,
            {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': Decimal(2),
             'output_cny_per_million': Decimal(8), 'cached_input_cny_per_million': Decimal(1)}, 'fake',
            {'model': 'fake-embedding', 'input_cny_per_million': '0.07', 'mode': 'native'},
            {'enabled': False, 'folder': 'data/fake/workspace', 'max_steps': 4, 'max_result_bytes': 200})
        memory = Memory(cfg, self.base_store, self.budget, Mock())
        memory.embedder = lambda: None
        self.addCleanup(memory.__exit__, None, None, None)
        files = SimpleNamespace(tools=[], capability_event=None, description='No files. ',
                                consume_capability_event=lambda: None,
                                invoke=lambda n, a, ap: ('not authorized', '被拒绝', n),
                                preview_summary=lambda n, a: n)
        native = ToolSet(files, NativeMemoryTools(memory, 8192)).native
        self.assertIsNone(native.events)
        self.assertNotIn('memory_timeline', [tool.name for tool in native.tools])
        for _ in range(2):  # first send shows candidates, the resend confirms the old path
            native.invoke('hold', {'content': 'A standalone fictional memory.', 'title': 'Standalone'})
        self.assertEqual(len(fixture_event_read(memory, 'events')), 0)



    def test_move_last_stage_archives_atomically_and_rolls_back_on_archive_failure(self):
        from veil.brain.storage import brain_writer
        self.save('First part of the lantern walk.', 'Lantern walk')
        self.save('Second part of the lantern walk.', 'Lantern walk')
        event_id = next(iter(self.native.events.events()))
        old_key = self.native.events.events()[event_id]['memory_id']
        stages = self.native.events.stages(event_id)
        new_id = self.native.events.split_event(event_id, [stages[0]['stage_id']], 'Lantern start')
        self.assertIsNotNone(new_id)

        # The panel may lock either end after the initial visibility check.
        for key in (old_key, self.native.events.events()[new_id]['memory_id']):
            self.native.sidecar.set_locked(key, True)
            with patch.object(self.native.events, 'locked', return_value=False):
                self.assertFalse(self.native.events.move_stage(stages[1]['stage_id'], new_id))
            self.native.sidecar.set_locked(key, False)

        # If archiving the emptied memory fails, the whole move transaction must roll back:
        # neither closing the source event nor leaving the old memory recallable under a closed event.
        with patch.object(brain_writer, 'apply_set_state', side_effect=RuntimeError('archive boom')):
            with self.assertRaisesRegex(RuntimeError, 'archive boom'):
                self.native.events.move_stage(stages[1]['stage_id'], new_id)
        self.assertEqual(self.native.events.events()[event_id]['status'], 'open')
        self.assertEqual(len(self.native.events.stages(event_id)), 1)
        self.assertTrue(self.memory.refresh_visibility(old_key))

        # On normal completion, the emptied event closes and the old memory is archived and unrecallable.
        self.assertTrue(self.native.events.move_stage(stages[1]['stage_id'], new_id))
        old_event = self.native.events.events()[event_id]
        self.assertEqual(old_event['status'], 'closed')
        self.assertEqual(old_event['closed_reason'], 'emptied')
        self.assertFalse(self.memory.refresh_visibility(old_key))
        self.assertTrue(self.memory.is_archived(old_key))
        hits = self.memory.search_candidates('lantern walk', 8)
        self.assertNotIn(old_key, [row['id'] for row in hits])

    def test_continuation_reports_pending_without_idle_dream_embedding(self):
        self.save('The rooftop telescope broke.', 'Telescope')
        text, state, _ = self.native.invoke('breath_search', {'query': 'telescope'})
        key = next(iter(self.native.search_results))
        self.assertIn(key, text)
        text, state, _ = self.native.invoke('hold', {
            'title': 'Telescope', 'content': 'We repaired the lens.', 'link_to': key})
        self.assertEqual(state, '成功', text)
        self.assertIn('search index is pending', text)
        embed = Mock(return_value=[0.3] * 1024)
        self.memory.embedder = lambda: (lambda text: embed(text))
        for reason in ('startup', 'tidy'):
            self.native.events.dream_pass(reason)
        def vector_state():
            return self.memory._brain_read(lambda reader: reader.connection.execute(
                'SELECT vector_state FROM memories WHERE id=?', (key,)).fetchone()[0])

        embed.assert_not_called()
        self.assertEqual(vector_state(), 'pending')
        self.save('The train left just as it started snowing.', 'Train ride')
        self.assertEqual(vector_state(), 'ready')

    def test_record_succeeds_locally_when_embedder_fails_and_cache_error_does_not_mask_commit(self):
        self.memory.embedder = Mock(side_effect=RuntimeError('embedding service down'))
        receipt = self.native.events.record(
            'We tested the rooftop telescope in the rain.', 'Rooftop telescope',
            at='2026-11-22T20:00:00+08:00')
        self.assertFalse(receipt.get('pending', False))
        self.assertTrue(receipt.get('index_pending'))
        memory_id = receipt['memory_id']
        self.assertIn('rooftop telescope', self.memory.content_for(memory_id, refresh=True).lower())
        hits = self.memory.search_candidates('telescope rain', 8)
        self.assertIn(memory_id, [row['id'] for row in hits])

        # Non-critical cache hook failure after commit must not turn a committed record into pending.
        with patch.object(self.memory, 'record_native_update', side_effect=RuntimeError('cache glitch')):
            second = self.native.events.record(
                'Later the clouds cleared and we saw Jupiter.', 'Rooftop telescope',
                event_id=receipt['event_id'], at='2026-11-22T21:00:00+08:00')
        self.assertFalse(second.get('pending', False))
        self.assertEqual(second['event_id'], receipt['event_id'])
        self.assertIn('Jupiter', self.memory.content_for(memory_id, refresh=True))

if __name__ == '__main__':
    unittest.main()

