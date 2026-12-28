"""Ticket 421: a new experience joins the old story, is saved whole, and can be recovered.

All data and models here are fictional; no paid call is made. The tests go through the real save
entry points (NativeMemoryTools.hold, ExperienceMemory.run_if_due, EventMemory.record/revise/retry)
on the real local ledger, with only the model and Ombre transport faked.
"""
import json
import sqlite3
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock
from unittest.mock import Mock, patch

from test_brain_writer import edit_seed
from test_event_memory import EventFixture
from test_memory import seed_brain_memory
from test_native_memory import fixture_event_append, fixture_event_read

from tests.chat_fixture import _text_message
from veil.brain.event_memory import EventMemory
from veil.brain.experience_memory import ExperienceMemory, load_settings
from veil.brain.memory_agent import Memory
from veil.brain.storage import brain_events, brain_migrate, brain_writer
from veil.chat.interactions import delete_messages, edit_message
from veil.core.agent_types import BudgetExceeded, UserError
from veil.core.veil_agent import Budget, Character, Chat


def entities(text):
    """The fake model compares candidate words, not program-side grouping."""
    import re
    return set(re.findall('[a-z]{4,}', text.casefold())) - {
        'then', 'said', 'that', 'after', 'before', 'been', 'were', 'their', 'when',
        'later', 'about', 'first', 'still', 'with', 'here', 'this', 'from',
    }


class RouterModel:
    """One fake model for both the tidy and the event layer: group by shared entities, write a story
    from the stages it was given, and answer the tidy with the queued entry JSON."""

    def __init__(self, entries=None, merge=True):
        self.entries = entries or []
        self.updates = []
        self.merge = merge
        self.requests = []
        self.group_decisions = []
        self.story_calls = 0

    def __call__(self, messages, **kwargs):
        self.requests.append(json.loads(json.dumps(messages)))   # snapshot, never the live object
        try:
            payload = json.loads(messages[-1]['content'])
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and 'new_stage' in payload:
            stage = str(payload['new_stage'].get('text') or '')
            choice, best = None, 0
            if self.merge:
                mine = entities(stage)
                for candidate in payload.get('candidates') or []:
                    theirs = entities(' '.join([str(candidate.get('title') or ''),
                                                str(candidate.get('story') or ''),
                                                ' '.join(candidate.get('recent') or [])]))
                    score = len(mine & theirs)
                    if score > best:
                        best, choice = score, candidate['event_id']
                if best < 1:
                    choice = None
            self.group_decisions.append(choice)
            return (json.dumps({'event_id': choice, 'confidence': 0.9 if choice else 0.4,
                                'reason': 'fictional router'}), 1, 1, 0, None)
        if isinstance(payload, dict) and 'stages' in payload:
            self.story_calls += 1
            parts = []
            if payload.get('existing_story') and not payload.get('review_all_stages'):
                parts.append(str(payload['existing_story']))
            parts += [f"{str(stage.get('at'))[:10]} {stage.get('text')}" for stage in payload['stages']]
            for belief in payload.get('beliefs') or []:
                parts.append(f"At the time I thought {belief['belief']} ({str(belief['at'])[:10]}).")
            return (json.dumps({'story': '\n\n'.join(parts)}), 1, 1, 0, None)
        if isinstance(payload, dict) and ('entries' in payload or 'updates' in payload):
            return (json.dumps({'entries': self.entries, 'updates': self.updates}, ensure_ascii=False), 1, 1, 0, None)
        if isinstance(payload, dict) and 'messages' in payload and 'earlier_entries' in payload:
            return (json.dumps({'entries': self.entries, 'updates': self.updates}, ensure_ascii=False), 1, 1, 0, None)
        return (json.dumps({'entries': [], 'updates': []}), 1, 1, 0, None)


class Fixture(EventFixture):
    def setUp(self):
        super().setUp()
        provider = {'model': 'fake', 'max_input_tokens': 60000, 'input_cny_per_million': Decimal(2),
                    'output_cny_per_million': Decimal(8), 'cached_input_cny_per_million': Decimal(1)}
        self.cfg = Character('fake', 'Peter', 'fictional persona', 20, 4096, provider, 'fake',
            {'model': 'fake-embedding', 'input_cny_per_million': '0.07', 'mode': 'native',
             'events': {'enabled': True, 'story_batch_chars': 1200}},
            {'enabled': False, 'folder': 'data/fake/workspace', 'max_steps': 4, 'max_result_bytes': 8192})
        self.model = RouterModel()
        self.open_memory(self.budget)

    def chat_row(self, when, text, message_id):
        self.store.append('fake/chat.jsonl', {'message_id': message_id, 'role': 'user',
                                              'content': text, 'time': when})


class ContinuationTests(Fixture):
    def test_ten_stages_can_keep_one_story_with_original_records(self):
        stamp = datetime.now().astimezone().isoformat()
        self.chat_row(stamp, 'I only wanted company.', 'm1')
        self.store.append('fake/chat.jsonl', {'time': stamp, 'role': 'assistant',
                                             'content': 'I will fix it.', 'message_id': 'm2'})
        self.store.append('fake/tools.jsonl', {'time': stamp, 'tool': 'save_note', 'state': 'failed',
                                              'detail': 'disk full', 'call_id': 'a1'})
        for name, canonical in [('hold', 'hold'), ('projection_alias', 'memory_read'), ('trace', 'trace')]:
            self.store.append('fake/tools.jsonl', {'time': stamp, 'tool': name, 'canonical_name': canonical,
                                                  'state': '成功', 'detail': 'old summary rather than evidence'})
        self.store.append('fake/autonomy.jsonl', {'finished_at': stamp, 'result': 'studied tides'})
        story = 'We watched the tide.'
        requests = []

        def compose(messages, **kwargs):
            payload = json.loads(messages[-1]['content'])
            requests.append(payload)
            return json.dumps({'story': None if payload['existing_story'] else story}), 1, 1, 0, 'stop'

        self.events.model = compose
        receipt, status, _ = self.save('First walk.', 'Tide')
        self.assertEqual(status, '成功', receipt)
        records = requests[0]['stages'][0]['nearby_records']
        self.assertEqual({r['outer_sender']: r['text'] for r in records if r['kind'] == 'chat'},
                         {'user': 'I only wanted company.', 'assistant': 'I will fix it.'})
        tool, = [r for r in records if r['kind'] == 'tool']
        self.assertEqual((tool['tool'], tool['state'], tool['text']), ('save_note', 'failed', 'disk full'))
        self.assertTrue(any(r['text'] == 'studied tides' for r in records))
        search, _, _ = self.native.invoke('recall', {'query': 'Tide'})
        mid = search.split('[Memory ID: ')[1].split(' |')[0]
        eid = search.split('memory_timeline event_id: ')[1].split(']')[0]
        before, _, _ = self.native.invoke('read_memory', {'memory_id': mid})
        self.assertIn(story, json.loads(before)['text'])
        for i in range(2, 11):
            receipt, status, _ = self.save(f'Walk {i}.', 'Tide', link_to=mid)
            self.assertEqual(status, '成功', receipt)
        self.assertEqual([len(p['stages']) for p in requests], [1] * 10)
        read, _, _ = self.native.invoke('read_memory', {'memory_id': mid})
        self.assertEqual(json.loads(read)['text'], json.loads(before)['text'])
        line, _, _ = self.native.invoke('memory_timeline', {'event_id': eid})
        self.assertIn('of 10', line)
        self.assertIn('Walk 8.', line)

    def test_eighth_stage_keeps_revision_and_uses_only_new_material(self):
        for i in range(7):
            receipt, status, _ = self.save(f'Blue lantern observation {i}.', 'Blue lantern')
            self.assertEqual(status, '成功', receipt)
        search, status, _ = self.native.invoke('recall', {'query': 'Blue lantern'})
        self.assertEqual(status, '成功', search)
        mid = search.split('[Memory ID: ')[1].split(' |')[0]
        eid = search.split('memory_timeline event_id: ')[1].split(']')[0]
        correction = 'The lantern was a reflection in the window.'
        receipt, status, _ = self.save(correction, target_id=mid)
        self.assertEqual(status, '成功', receipt)
        final = 'I finally saw the reflection move with the window.'
        seen = []

        def compose(messages, **kwargs):
            seen.append(messages)
            return json.dumps({'reasoning': 'draft', 'story': final}), 4, 3, 0, 'stop'

        self.events.model = compose
        receipt, status, _ = self.save('The glass moved.', link_to=mid)
        self.assertEqual(status, '成功', receipt)
        self.assertEqual(len(seen), 1)
        payload = json.loads(seen[0][-1]['content'])
        self.assertIn('"story"', seen[0][0]['content'])
        self.assertEqual(payload['existing_story'], correction)
        self.assertFalse(payload['review_all_stages'])
        self.assertEqual([s['text'] for s in payload['stages']], ['The glass moved.'])
        read, status, _ = self.native.invoke('read_memory', {'memory_id': mid})
        self.assertEqual(status, '成功', read)
        self.assertIn(final, json.loads(read)['text'])
        self.assertNotIn('draft', json.loads(read)['text'])
        self.assertIn(correction, [v['old_story'] for v in self.events.detail(eid)['versions']])
        self.events.model = lambda *a, **k: ('planning then ' + json.dumps({'story': 'draft'}), 1, 1, 0, 'stop')
        receipt, status, _ = self.save('One last look.', link_to=mid)
        self.assertIn('pending', receipt)
        self.assertEqual(self.events.detail(eid)['story'], final)
        line, status, _ = self.native.invoke('memory_timeline', {'event_id': eid})
        self.assertEqual(status, '成功', line)
        self.assertIn('One last look.', line)

    def test_the_shared_experience_cap_is_atomic(self):
        provider = self.cfg.provider
        cap = (provider['max_input_tokens'] * provider['input_cny_per_million']
               + self.cfg.max_output_tokens * provider['output_cny_per_million']) / Decimal(1_000_000)
        barrier = threading.Barrier(2)
        outcomes = []

        def reserve():
            barrier.wait()
            try:
                self.budget.reserve(self.cfg, accounting='event-story', category='experience_memory',
                                    category_daily=cap)
                outcomes.append('reserved')
            except BudgetExceeded:
                outcomes.append('blocked')

        threads = [threading.Thread(target=reserve) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertCountEqual(outcomes, ['reserved', 'blocked'])

    def test_peter_hold_uses_the_same_experience_daily_cap(self):
        self.memory.cfg.memory['experience'] = {'daily_budget_cny': Decimal('0')}
        guarded = self.open_tools()
        result, state, _ = guarded.invoke('hold', {
            'title': 'A capped save', 'content': 'A fictional stage saved under the daily cap.'})
        self.assertEqual(state, '成功', result)
        self.assertEqual(self.model.requests, [])
        event = next(iter(guarded.events.events().values()))
        self.assertTrue(event['story_pending'])

    def test_a_budget_blocked_story_rebuild_does_not_duplicate_old_stages(self):
        first = self.events.record('OLD-STAGE-MARK.', 'The lamp', at='2026-11-20T10:00:00+08:00')
        before = self.events.events()[first['event_id']]['story_through_id']
        guarded = EventMemory(self.memory, {'enabled': True}, model=RouterModel(),
                              budget=self.budget,
                              cost_category='experience_memory', daily_cap=Decimal('0'))
        guarded.record('NEW-STAGE-MARK.', 'The lamp', event_id=first['event_id'],
                       at='2026-11-21T10:00:00+08:00')
        pending = guarded.events()[first['event_id']]
        self.assertTrue(pending['story_pending'])
        self.assertEqual(pending['story_through_id'], before)
        self.events.dream_pass('tidy')
        rebuilt = self.events.events()[first['event_id']]['story']
        self.assertEqual(rebuilt.count('OLD-STAGE-MARK'), 1)
        self.assertEqual(rebuilt.count('NEW-STAGE-MARK'), 1)

    def test_three_developments_become_one_experience_with_both_first_times(self):
        first = ('Nov 20 15:25. She asked me to test whether I could see she had read a message and not '
                 'answered. I reported the read receipt back to her.')
        second = ('Nov 21 10:02. The first time I used the read receipt on purpose to tease her, I said she '
                  'was pretending not to see me.')
        third = ('Nov 22 21:40. She told me which read-receipt timings were fun and which made her feel bad, '
                 'and I wrote both down.')
        for index, (text, title) in enumerate([(first, 'The read receipt test'),
                                               (second, 'The read receipt tease'),
                                               (third, 'She explained the timing')]):
            if index == 1:  # restart on the same store before an autonomous continuation
                self.native = self.open_tools()
                self.assertFalse(fixture_event_read(self.memory, 'event-dream-report'))
                self.native.autonomy_mode = True
            result, state, _ = self.save(text, title)
            self.assertEqual(state, '成功', result)
        events = self.events.events()
        self.assertEqual(len(events), 1, 'one experience, not three fragments')
        event = next(iter(events.values()))
        self.assertEqual(len(self.events.stages(event['event_id'])), 3)
        self.assertEqual(len(self.rows()), 1, 'one memory for the whole experience')
        story = self.events.detail(event['event_id'])['story']
        for fragment in ('read receipt', 'tease', 'fun', 'feel bad'):
            self.assertIn(fragment, story)
        rendered, state, _ = self.native.invoke('memory_timeline', {'event_id': event['event_id']})
        self.assertEqual(state, '成功')
        self.assertIn('pretending not to see me', rendered)
        self.assertIn('feel bad', rendered)
        self.assertTrue(self.events.detail(event['event_id'])['versions'])

    def test_similar_discussions_and_a_separate_fight_are_not_one_experience(self):
        # The model (here switched off) must decide from the story, not from a shared word; with it saying
        # "not the same experience" the program keeps two independent ones.
        self.model.merge = False
        self.save('The model settings page argument and who should fix it.', 'The settings argument')
        result, state, _ = self.save('A separate argument that same evening about the account being suspended.',
                                     'The account argument')
        self.assertEqual(state, '成功', result)
        self.assertEqual(len(self.events.events()), 2)
        self.assertEqual(len(self.rows()), 2)

    def test_without_a_confirmed_relationship_the_program_does_not_merge_by_itself(self):
        # Same title and the same day are only candidates. With no model decision the program keeps two
        # independent experiences and records the candidate link instead of forcing them together.
        self.events.model = None
        self.save('We argued about the file list.', 'The argument')
        self.save('We argued about the file list again.', 'The argument')
        events = self.events.events()
        self.assertEqual(len(events), 2)
        # The first save had no candidate at all, so it starts open; the second one has a candidate but no
        # confirmed relationship, so it stays uncertain with the candidate link kept.
        newest = max(events.values(), key=lambda event: str(event.get('last_at') or event.get('last_saved_at')))
        self.assertEqual(newest.get('status'), 'uncertain')
        self.assertTrue(any(event.get('candidate_links') for event in events.values()))

    def test_an_uncertain_relationship_keeps_both_experiences_and_a_candidate_link(self):
        class Unsure(RouterModel):
            def __call__(self, messages, **kwargs):
                payload = json.loads(messages[-1]['content']) if messages else {}
                if isinstance(payload, dict) and 'new_stage' in payload:
                    candidate = (payload.get('candidates') or [{}])[0].get('event_id')
                    self.group_decisions.append(candidate)
                    return (json.dumps({'event_id': candidate, 'confidence': 0.2,
                                        'reason': 'not sure'}), 1, 1, 0, None)
                return super().__call__(messages, **kwargs)
        self.events.model = Unsure()
        self.save('We tested the memory budget together.', 'The memory budget test')
        self.save('Later we tested the memory budget on a phone.', 'The memory budget test')
        events = self.events.events()
        self.assertEqual(len(events), 2)
        newest = max(events.values(), key=lambda event: str(event.get('last_at') or event.get('last_saved_at')))
        self.assertEqual(newest.get('status'), 'uncertain')
        self.assertTrue(newest.get('candidate_links'))
        self.assertEqual(len(self.events.stages(newest['event_id'])), 1)

    def test_explicit_target_must_be_visible_and_current(self):
        result, state, _ = self.save('A first fictional stage about the blue lamp.', 'The blue lamp')
        self.assertEqual(state, '成功', result)
        event_id = next(iter(self.events.events()))
        key = self.events.events()[event_id]['memory_id']
        self.assertEqual(self.native.invoke('read_memory', {'memory_id': key})[1], '成功')
        # Archived target: an explicit link_to must not silently write into something Lan cannot see.
        self.memory.call('trace_mem', {'bucket_id': key, 'archive': True})
        self.assertFalse(self.memory.refresh_visibility(key))
        result, state, _ = self.save('A hidden continuation.', 'The blue lamp', link_to=key)
        self.assertEqual(state, '被拒绝', result)
        self.assertEqual(len(self.events.stages(event_id)), 1)
        # Unknown event id: refused before anything is written.
        with self.assertRaises(ValueError):
            self.events.record('An orphan stage.', 'Nowhere', event_id='e-does-not-exist')

    def test_a_recorded_stage_cannot_be_repointed_to_another_experience(self):
        self.events.model = None
        first = self.events.record('A fictional stage.', 'One', source_key='chat:one')
        other = self.events.record('A different fictional stage.', 'Two', source_key='chat:two')
        self.assertNotEqual(first['event_id'], other['event_id'])
        with self.assertRaises(ValueError):
            self.events.record('A fictional stage.', 'One', event_id=other['event_id'], source_key='chat:one')
        self.assertEqual(len(self.events.stages(first['event_id'])), 1)
        self.assertEqual(len(self.events.stages(other['event_id'])), 1)

    def test_locked_reviewed_story_is_not_overwritten_but_the_stage_is_kept(self):
        self.save('She asked me to keep the lamp by the bed.', 'The blue lamp')
        event_id = next(iter(self.events.events()))
        key = self.events.events()[event_id]['memory_id']
        before = self.rows()[key]['content']
        self.native.sidecar.set_locked(key, True)
        with patch.object(self.events.story, 'compose', side_effect=AssertionError('must not buy a discarded story')):
            result, state, _ = self.save('Later she moved the lamp to the desk.', 'The blue lamp')
        self.assertEqual(state, '成功', result)
        self.assertIn('locked', result)
        event = self.events.events()[event_id]
        self.assertEqual(len(self.events.stages(event_id)), 2)
        self.assertNotIn('desk', event.get('story') or '')
        self.assertIn('desk', self.events.stages(event_id)[-1]['text'])
        self.assertTrue(event.get('story_pending'))
        self.assertEqual(self.rows()[key]['content'], before, 'the reviewed projection was not rewritten')
        self.assertTrue(event.get('pending_review'))
        self.assertTrue(fixture_event_read(self.memory, 'event-review'))
        self.native.sidecar.set_locked(key, False)
        self.events.dream_pass('tidy')
        updated = self.events.detail(event_id)
        self.assertFalse(updated['story_pending'])
        self.assertIn('desk', updated['story'])
        self.assertIn('desk', self.rows()[key]['content'])

    def test_a_version_written_during_the_story_call_is_not_overwritten(self):
        self.save('She asked me to keep the lamp by the bed.', 'The blue lamp')
        event_id = next(iter(self.events.events()))
        original = self.events.events()[event_id]
        conflict = {'write': False}
        outer = self

        class Racing(RouterModel):
            def __call__(self, messages, **kwargs):
                payload = json.loads(messages[-1]['content']) if messages else {}
                if isinstance(payload, dict) and 'stages' in payload and not conflict['write']:
                    conflict['write'] = True
                    newer = {**original, 'revision': int(original.get('revision') or 0) + 1,
                             'story': 'A newer story from another save.', 'dirty': False}
                    fixture_event_append(outer.memory, 'events', newer)
                return super().__call__(messages, **kwargs)

        self.events.model = Racing()
        saved = self.events.record('Later she moved the lamp to the desk.', 'The blue lamp')
        self.assertTrue(saved.get('pending') or saved.get('version_conflict'))
        event = self.events.events()[event_id]
        self.assertEqual(event.get('story'), 'A newer story from another save.')
        self.assertEqual(len(self.events.pending_stages()), 1)
        # Recovery folds the journaled stage into the newer version without losing it.
        self.events.retry_pending()
        self.assertEqual(self.events.events()[event_id]['story'], 'A newer story from another save.')
        self.events.dream_pass('tidy')
        self.assertEqual(json.loads(self.events.model.requests[-1][-1]['content'])['existing_story'],
                         'A newer story from another save.')
        self.assertEqual(len(self.events.stages(event_id)), 2)
        self.assertIn('desk', self.events.events()[event_id].get('story') or '')

    def test_recovery_keeps_one_committed_stage_for_two_journal_rows_of_one_batch(self):
        snapshot = {'event_id': 'e-20261120-test', 'title': 'The batch', 'status': 'open',
                    'first_at': '2026-11-20T10:00:00+08:00', 'last_at': '2026-11-20T10:00:00+08:00',
                    'stage_count': 0, 'entities': ['lamp'], 'dirty': False}
        base = {'event_id': 'e-20261120-test', 'source_key': 'chat:entry:0', 'state': 'pending',
                'entities': ['lamp'], 'facts': {'dates': [], 'numbers': [], 'files': []},
                'event_row': snapshot, 'at': '2026-11-20T10:00:00+08:00', 'occurred_at': None,
                'at_known': False, 'saved_at': '2026-11-20T10:00:00+08:00'}
        fixture_event_append(self.memory, 'event-stages',
                          {**base, 'stage_id': 's-older', 'text': 'The older wording.', 'saved_at': '2026-11-20T10:00:00+08:00'})
        fixture_event_append(self.memory, 'event-stages',
                          {**base, 'stage_id': 's-newer', 'text': 'The newer wording.', 'saved_at': '2026-11-20T11:00:00+08:00'})
        self.assertEqual(self.events.retry_pending(), 1)
        stages = self.events.stages('e-20261120-test')
        self.assertEqual(len(stages), 1)
        self.assertEqual(stages[0]['text'], 'The newer wording.')
        states = {row['stage_id']: row['state'] for row in self.events.story.read_events('event-stages')}
        self.assertEqual(states['s-older'], 'superseded')
        self.assertEqual(states['s-newer'], 'committed')

    def test_occurrence_time_is_kept_apart_from_the_save_time(self):
        happened = (datetime.now().astimezone() - timedelta(minutes=5)).replace(microsecond=0)
        self.chat_row(happened.isoformat(), 'a fictional line about the charcoal note', 'm-1')
        saved = self.events.record('She wrote one word on the charcoal note.', 'The charcoal note')
        stage = self.events.stages(saved['event_id'])[0]
        self.assertTrue(stage['at_known'])
        self.assertEqual(stage['at'], happened.isoformat())
        self.assertNotEqual(stage['saved_at'], stage['at'])
        self.assertGreater(stage['saved_at'], stage['at'])
        self.assertEqual(stage.get('source', {}).get('kind'), 'chat')
        rendered, _, _ = self.events.timeline(saved['event_id'])
        self.assertIn('source: chat', rendered)

    def test_an_unknown_date_stays_unknown(self):
        saved = self.events.record('Something whose day I cannot place.', 'An unclear day')
        stage = self.events.stages(saved['event_id'])[0]
        self.assertFalse(stage['at_known'])
        self.assertIsNone(stage['at'])
        self.assertIsNone(stage['occurred_at'])
        event = self.events.events()[saved['event_id']]
        self.assertIsNone(event['first_at'])
        self.assertIsNone(event['last_at'])
        rendered, _, _ = self.events.timeline(saved['event_id'])
        self.assertIn('日期未知', rendered)

    def test_an_unknown_date_keeps_save_order_without_claiming_an_occurrence_date(self):
        first = self.events.record('The dated beginning.', 'A timeline',
                                   at='2026-11-20T10:00:00+08:00')
        second = self.events.record('The later save with an unknown day.', 'A timeline',
                                    event_id=first['event_id'])
        ordered = self.events.stages(first['event_id'])
        self.assertEqual([row['stage_id'] for row in ordered], [first['stage_id'], second['stage_id']])
        self.assertIsNone(ordered[1]['at'])

    def test_a_long_story_rebuild_keeps_old_and_new_endings(self):
        # Two chunks at 1200 characters: the old version sliced one JSON at 16000 and could drop the tail.
        old = 'A fictional first day. ' + ('细节 ' * 700) + 'OLD-END-MARK.'
        result, state, _ = self.save(old, 'The long story')
        self.assertEqual(state, '成功', result)
        event_id = next(iter(self.events.events()))
        self.assertGreater(self.model.story_calls, 1, 'the material was sent in batches')
        result, state, _ = self.save('A fictional later day. NEW-END-MARK.', 'The long story')
        self.assertEqual(state, '成功', result)
        event = self.events.events()[event_id]
        self.assertIn('OLD-END-MARK', event.get('story') or '')
        self.assertIn('OLD-END-MARK', self.events.stages(event_id)[0]['text'])
        self.assertIn('NEW-END-MARK', event.get('story') or '')
        self.assertEqual(len(self.events.stages(event_id)), 2)
        self.assertEqual(set(event.get('story_coverage') or []),
                         {stage['stage_id'] for stage in self.events.stages(event_id)})

    def test_multibatch_split_rebuild_reviews_original_revision_with_all_retained_material(self):
        opening = 'The lantern was bright. ' * 33
        later = 'The window moved. ' * 43 + 'The lantern moved with the glass.'
        unrelated = 'A separate account argument. ACCOUNT-ONLY.'
        result, status, _ = self.save(opening, 'The lantern')
        self.assertEqual(status, '成功', result)
        search, status, _ = self.native.invoke('recall', {'query': 'lantern'})
        self.assertEqual(status, '成功', search)
        mid = search.split('[Memory ID: ')[1].split(' |')[0]
        eid = search.split('memory_timeline event_id: ')[1].split(']')[0]
        for text in (later, unrelated):
            receipt, status, _ = self.save(text, link_to=mid)
            self.assertEqual(status, '成功', receipt)

        correction = 'I no longer blame her: the lantern was just a reflection.'
        revision = correction + ' ' + unrelated
        _, status, _ = self.native.invoke('recall', {'query': 'lantern'})
        self.assertEqual(status, '成功')
        receipt, status, _ = self.save(revision, target_id=mid)
        self.assertEqual(status, '成功', receipt)
        moved = next(stage for stage in self.events.stages(eid) if stage['text'] == unrelated)
        requests = []

        def compose(messages, **kwargs):
            payload = json.loads(messages[-1]['content'])
            requests.append(payload)
            text = ' '.join(stage['text'] for stage in payload['stages'])
            if payload.get('earlier_stage_draft'):
                text = payload['earlier_stage_draft'] + ' ' + text
                if correction in payload['existing_story'] and later.strip() in text:
                    text = 'The lantern moved with the window. ' + correction
            return json.dumps({'story': text}), 1, 1, 0, 'stop'

        self.events.model = compose
        new_id = self.events.split_event(eid, [moved['stage_id']], 'The account argument')
        self.assertIsNotNone(new_id)
        self.assertEqual(len(requests), 3)  # Two batches for the old event, one for the moved stage.
        first, final = [payload for payload in requests
                        if all(stage['text'] != unrelated for stage in payload['stages'])]
        self.assertFalse(first['review_all_stages'])
        self.assertEqual(first['existing_story'], '')
        self.assertTrue(final['review_all_stages'])
        self.assertEqual(final['existing_story'], revision)
        self.assertEqual(final['earlier_stage_draft'], opening.strip())
        self.assertEqual(final['stages'][0]['text'], later)
        read, status, _ = self.native.invoke('read_memory', {'memory_id': mid})
        self.assertEqual(status, '成功', read)
        self.assertIn(correction, json.loads(read)['text'])
        self.assertNotIn('ACCOUNT-ONLY', json.loads(read)['text'])
        self.assertIn('ACCOUNT-ONLY', self.events.detail(new_id)['story'])

    def test_a_wrong_group_can_be_split_with_stories_indexes_and_sources_rebuilt(self):
        source = {'kind': 'chat', 'from': '2026-11-20T10:00:00+08:00',
                  'to': '2026-11-20T10:05:00+08:00', 'message_ids': ['u1', 'a1'], 'count': 2}
        first = self.events.record('The lamp was by the bed. BED-ONLY.', 'The lamp',
                                   at=source['to'], source=source, source_key='chat:u1|a1')
        event_id = first['event_id']
        second = self.events.record('A separate account argument happened. ACCOUNT-ONLY.', 'The lamp',
                                    event_id=event_id, at='2026-11-21T11:00:00+08:00',
                                    source={**source, 'from': '2026-11-21T10:55:00+08:00',
                                            'to': '2026-11-21T11:00:00+08:00',
                                            'message_ids': ['u2', 'a2']}, source_key='chat:u2|a2')
        new_id = self.events.split_event(event_id, [second['stage_id']], 'The account argument')
        self.assertIsNotNone(new_id)
        old, new = self.events.events()[event_id], self.events.events()[new_id]
        self.assertIn('BED-ONLY', old['story'])
        self.assertNotIn('ACCOUNT-ONLY', old['story'])
        self.assertIn('ACCOUNT-ONLY', new['story'])
        self.assertNotIn('BED-ONLY', new['story'])
        self.assertEqual(old['story_coverage'], [first['stage_id']])
        self.assertEqual(new['story_coverage'], [second['stage_id']])
        self.assertIn('BED-ONLY', self.memory.content_for(old['memory_id']))
        self.assertIn('ACCOUNT-ONLY', self.memory.content_for(new['memory_id']))
        reopened = self.open_tools().events
        self.assertEqual(reopened.stages(new_id)[0]['source']['message_ids'], ['u2', 'a2'])

    def test_failed_story_keeps_revision_and_stage_until_retry(self):
        self.save('She asked me to keep the lamp by the bed. OLD-FACT.', 'The blue lamp')

        class BrokenStory(RouterModel):
            def __call__(self, messages, **kwargs):
                payload = json.loads(messages[-1]['content']) if messages else {}
                if isinstance(payload, dict) and 'stages' in payload:
                    self.story_calls += 1
                    return ('', 1, 1, 0, 'length')       # always cut off
                return super().__call__(messages, **kwargs)

        self.events.model = BrokenStory()
        result, state, _ = self.save('Later she moved the lamp to the desk. NEW-FACT.', 'The blue lamp')
        self.assertEqual(state, '成功', result)
        event = next(iter(self.events.events().values()))
        self.assertIn('OLD-FACT', event.get('story') or '')
        self.assertNotIn('NEW-FACT', event['story'])
        self.assertIn('pending', result)
        self.assertTrue(event['story_pending'])
        self.assertEqual(self.events.model.story_calls, 1)
        self.events.dream_pass('tidy')
        self.assertEqual(self.events.events()[event['event_id']]['story'], event['story'])
        self.assertIn('NEW-FACT', self.events.timeline(event['event_id'])[0])
        self.events.model = self.model
        before = self.model.story_calls
        self.events.dream_pass('tidy')
        self.assertEqual(self.model.story_calls, before)
        with patch('veil.brain.event_memory.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.now().astimezone() + timedelta(minutes=16)
            self.events.dream_pass('tidy')
        rebuilt = self.events.events()[event['event_id']]
        self.assertFalse(rebuilt['story_pending'])
        self.assertIn('NEW-FACT', rebuilt['story'])

    def test_early_misunderstanding_and_later_correction_keep_their_order(self):
        first, state, _ = self.save('I thought she was angry about the lamp.',
                                    'The blue lamp', interpretation='She was angry with me about the lamp.')
        self.assertEqual(state, '成功', first)
        second, state, _ = self.save('Later she said she was only tired, not angry.',
                                     'The blue lamp', interpretation='She was tired, not angry with me.')
        self.assertEqual(state, '成功', second)
        event_id = next(iter(self.events.events()))
        stages = self.events.stages(event_id)
        self.assertEqual(len(stages), 2)
        detail = self.events.detail(event_id)
        beliefs = detail['belief_history']
        self.assertEqual(len(beliefs), 2)
        self.assertEqual(beliefs[0]['valid_from'], stages[0]['saved_at'])
        self.assertEqual(beliefs[0]['invalid_at'], stages[1]['saved_at'])
        self.assertIsNone(beliefs[1]['invalid_at'])
        self.assertIn('angry', detail['story'])
        self.assertIn('tired', detail['story'])

    def test_two_saves_at_once_do_not_lose_either_stage(self):
        errors = []

        def save(text):
            try:
                self.events.record(text, 'The lamp')
            except Exception as exc:                      # a real failure must be reported, not swallowed
                errors.append(exc)

        one = threading.Thread(target=save, args=('The lamp was on the desk.',))
        two = threading.Thread(target=save, args=('The lamp was by the bed.',))
        for thread in (one, two):
            thread.start()
        for thread in (one, two):
            thread.join(20)
        self.assertEqual(errors, [])
        events = self.events.events()
        self.assertEqual(len(events), 1)
        event_id = next(iter(events))
        self.assertEqual(len(self.events.stages(event_id)), 2)
        story = events[event_id].get('story') or ''
        self.assertIn('desk', story)
        self.assertIn('bed', story)

    def test_lans_manual_edit_is_not_overwritten_by_the_next_stage(self):
        self.save('She asked me to keep the lamp by the bed.', 'The blue lamp')
        event_id = next(iter(self.events.events()))
        key = self.events.events()[event_id]['memory_id']
        ok, message = self.native.panel_edit(key, {'content': 'Lan rewrote this memory herself.'})
        self.assertTrue(ok, message)
        detail = self.events.detail(event_id)
        self.assertEqual(detail['story'], 'Lan rewrote this memory herself.')
        self.assertEqual(detail['memory_id'], key)
        self.assertIn('lamp by the bed', detail['stages'][0]['text'])
        result, state, _ = self.save('Later the lamp moved to the desk.', 'The blue lamp')
        self.assertEqual(state, '成功', result)
        self.assertEqual(self.rows()[key]['content'], 'Lan rewrote this memory herself.')
        event = self.events.events()[event_id]
        self.assertNotIn('desk', event.get('story') or '')
        self.assertIn('desk', self.events.stages(event_id)[-1]['text'])
        self.assertTrue(event.get('story_pending'))
        self.assertTrue(event.get('pending_review'))
        self.assertTrue(any(row.get('event_id') == event_id
                            for row in fixture_event_read(self.memory, 'event-review')))

    def test_old_timeline_original_and_short_card_version_become_one_restorable_history(self):
        from veil.brain.event_story import story_projection
        self.events.settings['summary_chars'] = 120
        text = 'Lamp window. ' + 'old wool ' * 28 + 'EXACT HIDDEN PHRASE ' + 'wind ' * 30 + 'End.'
        saved = self.events.record(text, 'Lamp')
        eid, mid = saved['event_id'], saved['memory_id']
        story = self.events.detail(eid)['story']
        self.assertNotIn('EXACT HIDDEN PHRASE', story_projection(story, 120))
        with closing(brain_writer.connect_write(self.memory.brain_authority.db_path)) as db:
            edit_seed(db, mid, {'body': 'Later correction.'}, archive_raw=True)
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db, db:
            db.execute("UPDATE events SET story='Later correction.' WHERE event_id=?", (eid,))
            stamp = db.execute('SELECT time FROM versions WHERE memory_id=?', (mid,)).fetchone()[0]
            brain_events.append_ledger(db, 'event-version', {
                    'event_id': eid, 'memory_id': mid, 'at': stamp, 'old_story': story})
            db.execute("DELETE FROM meta WHERE key='event_history_v1'")
            brain_writer.apply_digest(db)
        for _ in range(2):
            brain_migrate.migrate_role(self.store, self.cfg.id)
        history, = self.native.panel_versions(mid)
        self.assertEqual((True, story), (history['restorable'], history['body']))
        self.assertEqual([story], [v['old_story'] for v in self.events.detail(eid)['versions']])
        self.assertTrue(self.native.panel_restore_version(mid, history['index'])[0])
        self.assertEqual(story, self.events.detail(eid)['story'])

    def test_upgrade_recognizes_pre660_panel_edit_without_rewriting_history(self):
        from veil.brain.storage.brain_migrate import migrate_role

        self.events.settings['summary_chars'] = 120
        self.model.merge = False
        cases, version_times = [], []
        for text, title in [('Blue lamp.', 'Lamp'), ('Blue observatory. ' + 'cold ' * 32 +
                             'HIDDEN KEY ' + 'night ' * 32 + 'Telescope.', 'Observatory')]:
            saved = self.events.record(text, title)
            eid, mid = saved['event_id'], saved['memory_id']
            full, previous = self.events.detail(eid)['story'], self.memory.content_for(mid)
            saved_at = datetime.fromisoformat(self.events.story.event(eid)['last_story_at'])
            edited_at = (saved_at.replace(microsecond=0) + timedelta(seconds=1)).isoformat()
            if title == 'Observatory':
                self.assertIn('HIDDEN KEY', full)
                self.assertNotIn('HIDDEN KEY', previous)
            edited = previous.replace('Blue', 'Red')
            # The old editor only wrote the search card, preserving its previous raw version.
            with closing(brain_writer.connect_write(self.memory.brain_authority.db_path)) as db:
                edit_seed(db, mid, {'body': edited}, archive_raw=True,
                                           operation_reason='Lan edited this memory in the memory page.')
                brain_writer.save_sidecar(db, {'memory_id': mid, 'kind': 'lan_edit',
                                              'time': edited_at})
            version_times.append((edited_at, mid))
            cases.append((eid, mid, text, full.replace('Blue', 'Red'), edited))
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db, db:
            db.executemany("UPDATE versions SET time=? WHERE memory_id=?", version_times)
            db.execute("DELETE FROM meta WHERE key IN ('panel_event_story_v1','experience_reviews_v1')")
            brain_writer.apply_digest(db)
        name = f'{self.cfg.id}/experience-memory.jsonl'
        self.store.append(name, {'kind': 'deferred-update', 'deferred_key': 'pre-660',
                                 'memory_id': cases[0][1], 'text': 'Lan’s original draft'})
        migrate_role(self.store, self.cfg.id)
        self.assertIn('manual-review', [r['kind'] for r in self.store.read(name)])
        # This role has already migrated its old experience drafts. A normal later startup
        # must not even scan those JSONL files again while reconciling an unrelated card.
        for _ in range(2):
            with patch('veil.brain.storage.brain_migrate.migrate_experience_reviews', side_effect=AssertionError):
                migrate_role(self.store, self.cfg.id)
            for eid, mid, original, story, edited in cases:
                detail = self.events.detail(eid)
                self.assertEqual(detail['stages'][0]['text'], original)
                self.assertEqual(detail['story'], story)
                self.assertEqual(self.memory.content_for(mid), edited)


class RepairTests(Fixture):
    def test_a_projection_failure_keeps_the_stage_and_is_recovered_by_the_next_save(self):
        with patch.object(self.memory.brain_authority, 'commit_event_bundle',
                          side_effect=OSError('fixture interrupted bundle')):
            result, state, _ = self.save('She wrote meh on the charcoal note.', 'The charcoal note')
        self.assertEqual(state, '出错', result)
        self.assertEqual(len(self.events.pending_stages()), 1)
        event_id = self.events.pending_stages()[0]['event_id']
        self.assertEqual(len(self.rows()), 0)
        self.assertEqual(self.events.retry_pending(), 1)
        self.assertEqual(self.events.retry_pending(), 0)
        result, state, _ = self.save('Later the charcoal note was still on the desk.', 'The charcoal note')
        self.assertEqual(state, '成功', result)
        event = self.events.events()[event_id]
        self.assertEqual(len(self.events.stages(event_id)), 2)
        self.assertEqual(len(self.rows()), 1)
        self.assertFalse(event.get('dirty'))

    def test_an_invisible_event_cannot_be_read_or_moved_into(self):
        self.model.merge = False
        self.save('A first fictional stage about the lamp.', 'First')
        self.save('A second fictional experience about the account.', 'Second')
        events = self.events.events()
        self.assertEqual(len(events), 2)
        first, second = list(events.values())
        key = first['memory_id']
        self.memory.call('trace_mem', {'bucket_id': key, 'archive': True})
        self.assertIsNone(self.events.detail(first['event_id']))
        self.assertIsNone(self.events.timeline(first['event_id']))
        stage_id = self.events.stages(first['event_id'])[0]['stage_id']
        self.assertFalse(self.events.move_stage(stage_id, second['event_id']))
        self.assertEqual(len(self.events.stages(second['event_id'])), 1)


class BackgroundFlowTests(Fixture):
    """The real tidy entry point on the real ledger, with a fake model only."""

    def make_feature(self, clock):
        budget = Budget(self.store, clock=lambda: clock[0])
        self.open_memory(budget)
        return ExperienceMemory(self.cfg, self.store, budget, self.model, 'fake/chat.jsonl', self.memory,
                                load_settings({'enabled': True}))

    def test_tidy_updates_a_visible_hold_and_separates_two_other_scenes(self):
        clock = ['2026-11-20T09:00:00+08:00']
        feature = self.make_feature(clock)
        old_story = 'I mistook the lantern for a star.\n\n' + 'I watched it flicker. ' * 300 + 'Then it dimmed.'
        self.events.model = lambda *a, **k: (json.dumps({'story': old_story}), 1, 1, 0, 'stop')
        receipt, status, _ = self.save('I mistook the lantern for a star.', 'Lantern')
        self.events.model = self.model
        self.assertEqual(status, '成功', receipt)
        for i, scene in enumerate(('lantern reflection', 'garden path', 'ocean swim')):
            self.chat_row(f'2026-11-20T10:0{i}:00+08:00', (scene + ' ') * 75, f'm{i}')
        clock[0] = '2026-11-20T11:00:00+08:00'
        self.model.merge = False
        requests = []

        def tidy(messages, **kwargs):
            payload = json.loads(messages[-1]['content'])
            requests.append(payload)
            prior = next(c for c in payload['earlier_entries'] if 'lantern' in c['text'])
            light, garden, swim = [m['n'] for m in payload['messages']]
            return json.dumps({'updates': [{'id': prior['id'], 'messages': [light],
                                            'text': 'I saw a lantern reflection.'}],
                               'entries': [{'title': 'Garden', 'messages': [garden], 'text': 'We marked the garden path.'},
                                           {'title': 'Swim', 'messages': [swim], 'text': 'I remember the ocean swim.'}]}), 4, 3, 0, 'stop'

        feature.model = tidy
        feature.events.model = self.model
        self.assertEqual(feature.run_if_due(), 'written')
        shown = requests[0]['earlier_entries'][0]
        self.assertIn(shown['event_id'], receipt)
        self.assertEqual(shown['stage_count'], 1)
        self.assertGreater(len(shown['text']), 6000)
        self.assertTrue(shown['text'].endswith('Then it dimmed.'))
        self.assertEqual(self.rows()[shown['id']]['content'], 'I saw a lantern reflection.')
        revisions = fixture_event_read(self.memory, 'event-revision')
        self.assertEqual(revisions[-1]['source']['message_ids'], ['m0'])
        self.assertNotIn('story', revisions[-1])
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(self.model.group_decisions, [])
        self.assertEqual(self.model.story_calls, 0)
        from veil.brain.storage.brain_read import query_library
        library = query_library(self.memory.brain_authority.db_path, source='experience')
        self.assertEqual(library['filtered'], 3)
        sources = {r['memory_id']: r['sources'][-1]['via'] for r in library['items']}
        self.assertEqual(sources.pop(shown['id']), 'experience-rewrite')
        self.assertEqual(set(sources.values()), {'experience'})
        for word, other in [('garden', 'ocean'), ('ocean', 'garden')]:
            found, status, _ = self.native.invoke('recall', {'query': word})
            self.assertEqual(status, '成功', found)
            event = found.split('memory_timeline event_id: ')[1].split(']')[0]
            line, status, _ = self.native.invoke('memory_timeline', {'event_id': event})
            self.assertIn(word, line)
            self.assertNotIn(other, line)

    def test_digest_retry_retains_source_of_already_committed_stage(self):
        feature = self.make_feature(['2026-11-20T11:00:00+08:00'])
        first = '2026-11-20T10:00:00+08:00'
        last = '2026-11-20T10:03:00+08:00'
        garden = {'kind': 'chat', 'from': first, 'to': first,
                  'message_ids': ['garden-source'], 'count': 1}
        swim = {**garden, 'from': last, 'to': last, 'message_ids': ['swim-source']}
        # A process interruption after the Brain write leaves no digest entry receipt.
        saved = feature.events.record('I remember the garden path.', 'Garden', at=first,
                                      source=garden, source_key='recovery-check:entry:0')
        self.assertEqual(feature._events(), [])
        feature._save_entry({'title': 'Ocean', 'text': 'I remember swimming.',
                             'continues': 'unrelated-memory'},
                            swim, 'recovery-check', 0)
        stage, = feature.events.stages(saved['event_id'])
        entry = feature._events()[-1]
        self.assertEqual(entry['memory_id'], saved['memory_id'])
        self.assertEqual(entry['stage_id'], stage['stage_id'])
        self.assertEqual(stage['source']['message_ids'], ['garden-source'])
        self.assertNotIn('source', entry)
        self.assertNotIn('continues', entry)
        self.assertNotIn('unrelated-memory', (feature.sidecar.get(saved['memory_id']) or {}).get('links', ()))

    def test_unconsumed_chat_becomes_one_experience_with_source_and_cursor(self):
        clock = ['2026-11-20T09:00:00+08:00']
        feature = self.make_feature(clock)
        rows = []
        for index in range(4):
            rows.append({'message_id': f'u{index}', 'role': 'user',
                         'content': f'第{index}句：我想把你的记忆系统整个换掉，' + '说明' * 300,
                         'time': f'2026-11-20T10:{index * 2:02d}:00+08:00'})
            rows.append({'message_id': f'a{index}', 'role': 'assistant',
                         'content': f'第{index}句：我不同意，这个想法有点怪。' + '理由' * 300,
                         'time': f'2026-11-20T10:{index * 2 + 1:02d}:00+08:00'})
        for row in rows:
            self.store.append('fake/chat.jsonl', row)
        clock[0] = '2026-11-20T11:00:00+08:00'
        self.model.entries = [{'title': '她想换记忆系统',
                               'text': '11月20日上午 Lan 说想把我记忆整个换掉，我没同意。'}]
        self.assertEqual(feature.run_if_due(), 'written')
        events = self.events.events()
        self.assertEqual(len(events), 1)
        event = next(iter(events.values()))
        stages = self.events.stages(event['event_id'])
        self.assertEqual(len(stages), 1)
        stage = stages[0]
        self.assertEqual(self.model.story_calls, 0)
        self.assertEqual(event['story'], self.model.entries[0]['text'])
        self.assertEqual(event['story_coverage'], [stage['stage_id']])
        self.assertFalse(event['story_pending'])
        self.assertTrue(stage['at_known'])
        self.assertTrue(stage['at'].startswith('2026-11-20T10:07'))
        self.assertEqual(stage['source']['kind'], 'chat')
        self.assertEqual(stage['source']['count'], 8)
        self.assertEqual(stage['source']['message_ids'][0], 'u0')
        self.assertTrue(self.rows())
        checkpoint = [row for row in self.store.read('fake/experience-memory.jsonl')
                      if row.get('kind') == 'checkpoint'][-1]
        self.assertEqual(checkpoint['written'], 1)
        self.assertEqual(checkpoint['covers']['to'][:16], '2026-11-20T10:07')
        # A new Memory (a new chat session) still reads the complete experience.
        reopened = Memory(self.cfg, self.base_store, Budget(self.base_store), Mock())
        reopened.embedder = lambda: None
        self.addCleanup(reopened.__exit__, None, None, None)
        self.assertIn('我没同意', reopened.content_for(event['memory_id']) or '')
        # A new session's recall (the same entry point chat uses) carries the whole story.
        recalled = reopened.context('what did she want to change about the memory system')
        self.assertTrue(any('我没同意' in str(message.get('content') or '') for message in recalled))

    def lamp_digest(self):
        clock = ['2026-11-20T09:00:00+08:00']
        feature = self.make_feature(clock)
        for index in range(4):
            self.store.append('fake/chat.jsonl', {'message_id': f'u{index}', 'role': 'user',
                                                  'content': 'A fictional lamp discussion. ' + 'detail ' * 300,
                                                  'time': f'2026-11-20T10:{index * 2:02d}:00+08:00'})
            self.store.append('fake/chat.jsonl', {'message_id': f'a{index}', 'role': 'assistant',
                                                  'content': 'A fictional answer about the lamp. ' + 'reply ' * 300,
                                                  'time': f'2026-11-20T10:{index * 2 + 1:02d}:00+08:00'})
        clock[0] = '2026-11-20T11:00:00+08:00'
        return feature

    def test_retry_after_stage_commit_uses_source_identity_even_when_model_rewords_it(self):
        feature = self.lamp_digest()
        original_text = 'The first wording of the fictional lamp story.'
        self.model.entries = [{'title': 'First lamp title', 'text': original_text}]
        append = self.store.append
        failed = {'done': False}

        def interrupt_after_stage(name, row):
            if (name == 'fake/experience-memory.jsonl' and row.get('kind') == 'entry'
                    and not failed['done']):
                failed['done'] = True
                raise OSError('fictional interruption after stage commit')
            return append(name, row)

        with mock.patch.object(self.store, 'append', side_effect=interrupt_after_stage):
            with self.assertRaises(OSError):
                feature.run_if_due()
        self.assertEqual(len(self.events.stages()), 1)
        self.assertFalse(any(row.get('kind') == 'entry'
                             for row in self.store.read('fake/experience-memory.jsonl')))

        self.model.entries = [{'title': 'Reworded lamp title',
                               'text': 'A different model wording for the same source batch.'}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        stage, entry = self.assert_saved_digest_stage(original_text)
        self.assertNotIn('source', entry)
        self.assertTrue(stage.get('source'))

    def assert_saved_digest_stage(self, original_text):
        stage, = self.events.stages()
        entry, = (row for row in self.store.read('fake/experience-memory.jsonl') if row.get('kind') == 'entry')
        self.assertEqual(stage['text'], original_text)
        self.assertEqual(entry['stage_id'], stage['stage_id'])
        self.assertNotIn('text', entry)
        return stage, entry


    def test_a_pending_stage_from_an_interrupted_batch_is_resumed_on_retry(self):
        feature = self.lamp_digest()
        self.model.entries = [{'title': 'First lamp title', 'text': 'The first wording of the lamp story.'}]
        upsert = brain_events.upsert_stage

        def interrupt_before_commit(connection, stage, **kwargs):
            if stage.get('state') == 'committed':
                raise OSError('fictional interruption before the stage commit')
            return upsert(connection, stage, **kwargs)

        with patch.object(brain_events, 'upsert_stage', side_effect=interrupt_before_commit):
            with self.assertRaises(UserError):
                feature.run_if_due()
        pending = self.events.pending_stages()
        self.assertEqual(len(pending), 1)
        identity = pending[0]['stage_id']
        self.assertEqual(len(self.events.stages()), 0)

        self.model.entries = [{'title': 'Reworded lamp title', 'text': 'The reworded lamp story.'}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        stage, _ = self.assert_saved_digest_stage('The first wording of the lamp story.')
        self.assertEqual(stage['stage_id'], identity)
        self.assertEqual(self.events.pending_stages(), [])

    def test_failed_erase_rolls_back_the_pending_draft_with_its_card(self):
        feature = self.make_feature(['2026-11-20T23:43:00+08:00'])
        mid = self.events.record('The lamp was repaired.', 'Lamp')['memory_id']
        saved = {'decisions': [{'kind': 'update', 'id': mid, 'text': 'A pending change.'}]}
        feature._save_digest(saved)
        with patch.object(brain_writer, '_purge_library_postings', side_effect=OSError('interrupted')):
            self.assertFalse(self.native.panel_delete(mid)[0])
        self.assertEqual(feature._pending_digest(), saved)
        self.assertTrue(self.native.panel_delete(mid)[0])
        self.assertEqual(feature._pending_digest()['decisions'], [])

    def test_interrupted_upgrade_preserves_the_pending_batch_once(self):
        feature = self.make_feature(['2026-11-20T23:43:00+08:00'])
        path = self.store.root / self.cfg.id / 'experience-pending.json'
        saved = {'key': 'chat:trip', 'decisions': [{'kind': 'update', 'id': 'lamp', 'text': 'new draft'}]}
        path.write_text(json.dumps(saved), encoding='utf-8')
        brain_migrate.migrate_role(self.store, self.cfg.id)
        self.assertFalse(path.exists())
        self.assertEqual(feature._pending_digest(), saved)
        path.write_text(json.dumps(saved), encoding='utf-8')
        brain_migrate.migrate_role(self.store, self.cfg.id)
        self.assertEqual(feature._pending_digest(), saved)
        self.assertFalse(path.exists())

    def test_two_entries_resume_in_original_slots_without_rebuying_the_prefix(self):
        self.check_interrupted_entries(erase=False)

    def test_erasure_between_commit_and_receipt_keeps_only_the_other_draft(self):
        self.check_interrupted_entries(erase=True)

    def test_erasure_after_recovery_read_cannot_replay_the_stale_draft(self):
        self.check_interrupted_entries(erase=True, during_resume=True)

    def check_interrupted_entries(self, *, erase, during_resume=False):
        clock = ['2026-11-20T23:43:00+08:00']
        self.cfg.provider['max_output_tokens'] = 256
        feature = self.make_feature(clock)
        original = 'Lamp and guitar. ' + 'rain ' * 125
        self.chat_row('2026-11-20T22:30:00+08:00', original, 'trip')
        entries = [dict(title=t, text=f'I found the {t}.', messages=[1]) for t in ('Lamp', 'Guitar')]
        feature.model = mock.Mock(return_value=(json.dumps(dict(entries=entries)), 5, 10, 0, 'stop'))
        self.model.merge = False
        append = self.store.append

        def interrupt(path, row):
            if path == feature.path and row['kind'] == 'entry':
                if not erase:
                    append(path, row)
                raise OSError('power loss')
            append(path, row)

        with patch.object(self.store, 'append', side_effect=interrupt), self.assertRaises(OSError):
            feature.run_if_due()
        def erase_first():
            mid, = self.rows()
            self.assertTrue(self.native.panel_delete(mid)[0])
            self.assertNotIn('Lamp', str(feature._pending_digest()))

        if erase and not during_resume:
            erase_first()

        self.cfg.provider['max_output_tokens'] = 8000
        clock[0] = '2026-11-21T00:20:00+08:00'
        resumed = self.make_feature(clock)
        resumed.model = mock.Mock(return_value=('{"entries":[]}', 5, 10, 0, 'stop'))
        resume = resumed._resume_digest

        def after_read(*args):
            if during_resume:
                erase_first()
            return resume(*args)

        with patch.object(resumed, '_resume_digest', side_effect=after_read):
            self.assertEqual(resumed.run_if_due(), 'written')
        self.assertFalse(resumed.pending())
        self.assertEqual(resumed.model.call_count, 1)
        sent = json.loads(resumed.model.call_args.args[0][-1]['content'])['messages']
        self.assertEqual(sent[0]['text'], original.strip()[384:])
        self.assertFalse(resumed._pending_digest())
        if erase:
            self.assertNotIn('Lamp', str(resumed.context()))
            stage, = self.events.stages()
            self.assertTrue(stage['source_key'].endswith(':entry:1'))
            self.assertEqual(stage['text'], 'I found the Guitar.')
        else:
            self.assertCountEqual([s['text'] for s in self.events.stages()], [e['text'] for e in entries])

    def test_partial_receipt_preserves_the_unseen_suffix_across_window_change(self):
        self.check_fragment_recovery(256, 115, 'checkpoint')

    def test_whole_chunk_recovers_from_sqlite_before_entry_receipt(self):
        self.check_fragment_recovery(1024, 320, 'entry')

    def test_partial_update_receipt_resumes_after_checkpoint_failure(self):
        self.check_fragment_recovery(256, 115, 'checkpoint', update=True)

    def check_fragment_recovery(self, cap, count, interrupted_at, *, update=False):
        clock = ['2026-11-20T23:43:00+08:00']
        self.cfg.provider['max_output_tokens'] = cap
        feature = self.make_feature(clock)
        if update:
            self.save('A lamp at the station.', 'Lamp')
        original = 'lamp ' * count + 'train ticket'
        self.chat_row('2026-11-20T22:30:00+08:00', original, 'trip')
        sent = []
        append = self.store.append

        def interrupt(path, record):
            if record.get('kind') == interrupted_at:
                raise OSError('power loss')
            append(path, record)

        def model(messages, **kwargs):
            data = json.loads(messages[-1]['content'])
            item, = data['messages']
            sent.append(item['text'])
            topic = 'Train' if 'train ticket' in item['text'] else 'Lamp'
            if update:
                entry = dict(id=data['earlier_entries'][0]['id'], messages=[item['n']], text=topic + ' at the station.')
                return json.dumps({'updates': [entry]}), 5, 10, 0, 'stop'
            entry = dict(title=topic, messages=[item['n']], text=topic + ' on the platform.')
            return json.dumps({'entries': [entry]}), 5, 10, 0, 'stop'

        feature.model = model
        with patch.object(self.store, 'append', side_effect=interrupt), self.assertRaises(OSError):
            feature.run_if_due()
        self.cfg.provider['max_output_tokens'] = 4096
        clock[0] = '2026-11-21T00:20:00+08:00'
        feature = self.make_feature(clock)
        feature.model = model
        self.assertEqual(feature.run_if_due(), 'written')
        self.assertFalse(feature.pending())
        self.assertEqual(''.join(sent).replace(' ', ''), original.replace(' ', ''))
        if not update:
            self.assertCountEqual([s['text'] for s in self.events.stages()], ['Lamp on the platform.', 'Train on the platform.'])
        self.assertIn('Train', str(feature.context()))

    def test_a_chunked_chat_message_reports_one_source_message(self):
        clock = ['2026-11-20T09:00:00+08:00']
        feature = self.make_feature(clock)
        body = 'A fictional long message. ' + ('detail ' * 500) + 'TAIL-UNIQUE'
        self.store.append('fake/chat.jsonl', {'message_id': 'u-long', 'role': 'user', 'content': body,
                                              'time': '2026-11-20T10:00:00+08:00'})
        self.store.append('fake/chat.jsonl', {'message_id': 'a-short', 'role': 'assistant',
                                              'content': 'An answer.', 'time': '2026-11-20T10:01:00+08:00'})
        clock[0] = '2026-11-20T11:00:00+08:00'
        self.model.entries = [{'title': 'The long message',
                               'text': '11月20日他说了一段很长的话，我记下了。'}]
        self.assertEqual(feature.run_if_due(), 'written')
        stage = self.events.stages()[0]
        self.assertEqual(stage['source']['count'], 2)       # u-long is one message, not its chunks
        self.assertEqual(stage['source']['message_ids'], ['u-long', 'a-short'])

    def test_shortened_message_retires_all_processed_chunks_after_restart(self):
        clock = ['2026-11-20T11:00:00+08:00']
        self.cfg.provider['max_output_tokens'] = 1024
        feature = self.make_feature(clock)
        self.chat_row('2026-11-20T10:00:00+08:00', 'OldPort. ' + 'detail ' * 700, 'city')
        self.model.merge = True
        for text in ('OldPort boat.', 'OldPort train.'):
            self.model.entries = [{'title': 'Trip', 'text': text, 'messages': [1]}]
            self.assertEqual(feature.run_if_due(force=True), 'written')
        self.assertTrue(feature.pending())
        self.assertEqual(len(self.events.stages()), 2)
        chat = Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory)
        edit_message(chat, 'city', 'New port.')
        self.assertNotIn('OldPort', str(feature.context()))
        self.model.entries = [{'title': 'Trip', 'text': 'New port.', 'messages': [1]}]
        self.assertEqual(self.make_feature(clock).run_if_due(force=True), 'written')
        stage, = self.events.stages()
        self.assertNotIn('OldPort', self.native.invoke('recall', {'query': 'OldPort'})[0])
        self.assertIn('New port.', self.events.timeline(stage['event_id'])[0])

    def test_edit_back_to_the_first_chunk_does_not_block_later_messages(self):
        clock = ['2026-11-20T11:00:00+08:00']
        self.cfg.provider['max_output_tokens'] = 1024
        feature = self.make_feature(clock)
        chat = Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory)
        original = 'OldPort. ' + 'detail ' * 700
        self.chat_row('2026-11-20T10:00:00+08:00', original, 'city')
        self.model.entries = [{'title': 'Trip', 'text': 'OldPort boat.', 'messages': [1]}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        edit_message(chat, 'city', 'NewPort.')
        edit_message(chat, 'city', original)
        self.chat_row('2026-11-20T10:01:00+08:00', 'Cat show.', 'other')
        self.assertEqual(self.make_feature(clock).run_if_due(force=True), 'written')
        self.assertEqual(len(self.events.stages()), 1)
        self.model.entries = []
        for _ in range(len(feature.pending())):
            if not feature.pending():
                break
            self.assertEqual(feature.run_if_due(force=True), 'skipped')
        self.assertFalse(feature.pending())

    def test_regeneration_hides_the_old_draft_and_retires_it_only_on_success(self):
        from veil.chat.processing import prepare_regeneration

        feature = self.make_feature(['2026-11-20T11:00:00+08:00'])
        for i, (role, text) in enumerate([('user', 'Friday?'), ('assistant', 'OldPort at noon.')]):
            self.store.append('fake/chat.jsonl', {'role': role, 'time': f'2026-11-20T10:0{i}:00+08:00',
                              'message_id': role, 'request_id': 'day', 'content': text})
        self.model.entries = [{'title': 'Trip', 'text': 'OldPort at noon.', 'messages': [1, 2]}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        model = Mock(return_value=(_text_message('New plan.'), 10, 2, 0))
        notices = []
        chat = Chat(self.cfg, self.store, feature.budget, model, memory=self.memory, output=notices.append)
        chat.experience = feature
        with self.memory.without_chat_drafts({'assistant'}):
            key, = self.memory.replacing_ids
            self.assertNotIn(key, self.native.invoke('mem_shelf', {})[0])
            self.assertNotIn('OldPort', self.native.invoke('recall', {'query': 'station'})[0])
            for name in ('read_memory', 'memory_history'):
                self.assertEqual(self.native.invoke(name, {'memory_id': key})[1], '被拒绝')
        self.assertIn('OldPort', self.native.invoke('read_memory', {'memory_id': key})[0])
        with patch.object(self.store, 'remove_records', side_effect=OSError), self.assertRaises(UserError):
            chat.send(**prepare_regeneration(chat, 'assistant'))
        self.assertNotIn('OldPort', str(model.call_args.args[0]))
        self.assertIn('OldPort', str(feature.context()))
        with patch.object(self.events, 'retire_chat_drafts', side_effect=OSError):
            chat.send(**prepare_regeneration(chat, 'assistant'))
            self.assertIn('自动整理的经历未能同步', ' '.join(notices))
            self.assertIn('OldPort', str(feature.context()))
            chat.send('What is the plan?')
            self.assertNotIn('OldPort', str(model.call_args.args[0]))
        chat = Chat(self.cfg, self.store, feature.budget, model, memory=self.memory)
        chat.experience = feature
        chat.send('What is the plan?')
        self.assertIn('New plan.', str(model.call_args.args[0]))
        self.assertNotIn('OldPort', str(model.call_args.args[0]))
        self.assertNotIn('OldPort', str(feature.context()))
        self.assertNotIn('OldPort', self.native.invoke('recall', {'query': 'OldPort'})[0])

    def test_source_retirement_keeps_handwritten_text_but_not_automatic_body_or_stages(self):
        feature = self.make_feature([datetime.now().astimezone().isoformat()])
        self.model.merge = False
        chat = Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory)
        for i, action in enumerate(('title', 'archive', 'lock', 'content')):
            with self.subTest(action=action):
                key = f'u{i}'
                self.chat_row(datetime.now().astimezone().isoformat(), 'OldPort station.', key)
                self.model.entries = [{'title': 'Trip', 'text': 'OldPort station.', 'messages': [1]}]
                self.assertEqual(feature.run_if_due(force=True), 'written')
                mid = next(r['memory_id'] for r in reversed(feature._events()) if r.get('kind') == 'entry')
                eid = self.events.event_for_memory(mid)
                if action == 'archive':
                    self.assertTrue(self.native.panel_archive(mid)[0])
                elif action == 'lock':
                    self.assertTrue(self.native.panel_lock(mid, True)[0])
                else:
                    self.assertTrue(self.native.panel_edit(mid, {action: 'NewPort'})[0])
                delete_messages(chat, [key])
                if action == 'archive':
                    self.assertFalse(self.native.panel_unarchive(mid)[0])
                if action == 'lock':
                    self.assertTrue(self.native.panel_lock(mid, False)[0])
                self.assertFalse(self.events.stages(eid))
                self.assertEqual(self.memory.refresh_visibility(mid), action == 'content')
                if action == 'content':
                    self.assertIn('NewPort', self.events.timeline(eid)[0])
                    self.assertNotIn('OldPort', self.native.invoke('memory_history', {'memory_id': mid})[0])
                    self.assertIn('OldPort', str(self.native.panel_versions(mid)))
                self.assertNotIn('OldPort', str(self.events.timeline(eid)))

    def test_retiring_consecutive_card_rewrites_in_either_order_never_revives_a_retired_version(self):
        clock = [datetime.now().astimezone().isoformat()]
        feature = self.make_feature(clock)
        self.model.entries = []
        chat = Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory)
        for mid, order in (('forward', [0, 1]), ('reverse', [1, 0])):
            seed_brain_memory(self.memory, mid, 'East station.', title='Station')
            for i, text in enumerate(('North station.', 'South station.')):
                self.chat_row(clock[0], text, mid + str(i))
                self.model.updates = [{'id': mid, 'messages': [1], 'text': text}]
                self.assertEqual(feature.run_if_due(force=True), 'written')
            delete_messages(chat, [mid + str(order[0])])
            self.assertEqual(self.memory.content_for(mid), 'South station.' if order[0] == 0 else 'North station.')
            delete_messages(chat, [mid + str(order[1])])
            self.assertEqual(self.memory.content_for(mid), 'East station.')
            history = self.native.invoke('memory_history', {'memory_id': mid})[0]
            self.assertIn('East station.', history)
            self.assertNotIn('North station.', history)
            self.assertNotIn('South station.', history)
            self.assertIn('South station.', str(self.native.panel_versions(mid)))

    def test_legacy_draft_survives_restart_until_its_source_changes(self):
        clock = [datetime.now().astimezone().isoformat()]
        feature = self.make_feature(clock)
        self.chat_row(clock[0], 'OldPort station.', 'legacy')
        self.model.entries = [{'title': 'Trip', 'text': 'OldPort station.', 'messages': [1]}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        self.memory.brain_authority.write_event_rows(lambda db: db.execute(
            "UPDATE event_stages SET payload_json=json_remove(payload_json,'$.source.version')"))
        self.assertIn('OldPort', str(self.make_feature(clock).context()))
        self.store.remove_records(f'{self.cfg.id}/chat.jsonl', [0])
        self.assertNotIn('OldPort', str(self.make_feature(clock).context()))

    def test_standalone_rewrite_recovers_after_interrupted_source_deletion(self):
        clock = [datetime.now().astimezone().isoformat()]
        feature = self.make_feature(clock)
        seed_brain_memory(self.memory, 'card', 'East station.', title='Station')
        self.chat_row(clock[0], 'OldPort station.', 'change')
        self.model.entries = []
        self.model.updates = [{'id': 'card', 'messages': [1], 'text': 'OldPort station.'}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        chat = Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory)
        with patch.object(self.events, 'retire_chat_drafts', side_effect=sqlite3.OperationalError('busy')):
            with self.assertRaises(UserError):
                delete_messages(chat, ['change'])
        self.assertEqual(self.memory.content_for('card'), 'OldPort station.')
        self.assertEqual(self.store.read(chat.path)[0]['message_id'], 'change')
        with patch.object(brain_writer, 'apply_digest', side_effect=sqlite3.OperationalError('disk full')):
            with self.assertRaisesRegex(UserError, '消息已更新'):
                delete_messages(chat, ['change'])
        self.assertFalse(self.store.read(chat.path))
        self.make_feature(clock)
        self.assertEqual(self.memory.content_for('card'), 'East station.')
        self.assertNotIn('OldPort', self.native.invoke('recall', {'query': 'station'})[0])

    def test_deleting_the_assistant_half_of_an_entry_rechecks_its_relationship_evidence(self):
        from test_learned_context import add_note

        self.cfg.profile = {'file': 'learned-context.json', 'learned': True}
        feature = self.make_feature(['2026-11-20T11:00:00+08:00'])
        chat = Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory)
        self.chat_row('2026-11-20T10:00:00+08:00', 'Meet on Friday.', 'day')
        self.store.append(chat.path, {'role': 'assistant', 'time': '2026-11-20T10:01:00+08:00',
                                      'message_id': 'reply', 'content': 'At the port.'})
        self.model.entries = [{'title': 'Trip', 'text': 'Friday at the port.', 'messages': [1, 2]}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        stage, = self.events.stages()
        add_note(chat.profile, 'relationship', 'Meet on Friday.', status='confirmed', sources=['event:' + stage['event_id']])
        self.assertEqual(chat.profile.relationship_items()[0]['status'], 'confirmed')
        delete_messages(chat, ['reply'])
        self.assertEqual(chat.profile.relationship_items()[0]['status'], 'uncertain')

    def test_removing_a_continuation_keeps_the_revision_and_retires_the_original_title(self):
        clock = ['2026-11-20T11:00:00+08:00']
        feature = self.make_feature(clock)
        self.chat_row('2026-11-20T10:00:00+08:00', 'OldPort closed.', 'first')
        self.model.entries = [{'title': 'OldPort', 'text': 'OldPort closed.'}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        mid, = self.rows()
        revised = 'NewPort reopened. ' + 'details ' * 65 + 'Friday.'
        self.chat_row('2026-11-20T10:01:00+08:00', revised, 'change')
        self.model.entries = []
        self.model.updates = [{'id': mid, 'messages': [1], 'text': revised}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        self.model.updates = []
        self.chat_row('2026-11-20T10:02:00+08:00', 'WestGate.', 'later')
        self.model.entries = [{'title': 'Trip', 'text': 'WestGate.', 'continues': mid, 'messages': [1]}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        self.assertIn('WestGate', self.memory.content_for(mid))
        chat = Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory)
        delete_messages(chat, ['later'])
        self.assertEqual(self.events.event_row_for_memory(mid)['story'], revised)
        delete_messages(chat, ['first'])
        self.open_memory(feature.budget)
        self.assertEqual(self.memory.title_for(mid), 'NewPort reopened.')
        self.assertEqual(self.events.event_row_for_memory(mid)['story'], revised)
        self.assertNotIn('OldPort', self.native.invoke('recall', {'query': 'OldPort'})[0])
        delete_messages(Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory), ['change'])
        self.assertTrue(self.memory.is_archived(mid))
        self.assertNotIn('OldPort', self.native.invoke('recall', {'query': 'OldPort'})[0])

    def test_editing_one_of_two_citations_retires_the_automatic_revision(self):
        feature = self.make_feature(['2026-11-20T11:00:00+08:00'])
        self.chat_row('2026-11-20T10:00:00+08:00', 'Boat.', 'first')
        self.model.entries = [{'title': 'Trip', 'text': 'Boat.'}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        mid, = self.rows()
        original = self.events.event_row_for_memory(mid)['story']
        self.chat_row('2026-11-20T10:01:00+08:00', 'Friday.', 'day')
        self.chat_row('2026-11-20T10:02:00+08:00', 'OldPort.', 'port')
        self.model.entries = []
        self.model.updates = [{'id': mid, 'messages': [1, 2], 'text': 'Friday at OldPort.'}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        self.assertIn('OldPort', self.memory.content_for(mid))
        edit_message(Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory), 'port', 'NewPort.')
        self.assertNotIn('OldPort', self.native.invoke('recall', {'query': 'OldPort'})[0])
        self.open_memory(feature.budget)
        self.assertEqual(self.events.event_row_for_memory(mid)['story'], original)
        self.assertIn('Boat', self.native.invoke('read_memory', {'memory_id': mid})[0])
        self.assertFalse(self.memory.is_archived(mid))

    def test_withdrawn_revision_restores_valid_evidence_for_dream_and_relationship(self):
        from test_learned_context import add_note

        from veil.brain.cognitive_consolidation import CognitiveConsolidator
        from veil.brain.dream_batch import build_payload

        self.cfg.profile = {'file': 'learned-context.json', 'learned': True}
        feature = self.make_feature(['2026-11-20T11:00:00+08:00'])
        self.chat_row('2026-11-20T10:00:00+08:00', 'Meet on Friday.', 'first')
        self.model.entries = [{'title': 'Trip', 'text': 'Meet on Friday.', 'messages': [1]}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        mid, = self.rows()
        self.model.entries = []
        self.chat_row('2026-11-20T10:01:00+08:00', 'Meet on Sunday.', 'later')
        self.model.updates = [{'id': mid, 'messages': [1], 'text': 'Meet on Sunday.'}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        chat = Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory)
        delete_messages(chat, ['later'])
        self.open_memory(feature.budget)
        chat = Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory)
        dream = CognitiveConsolidator(self.cfg, self.store, feature.budget, Mock(),
                                     memory=self.memory, profile=chat.profile, now_fn=feature.budget.clock)
        payload = build_payload(dream.select_batch(dream._load_state(), dream.settings()), as_of=feature.budget.clock())
        item = next(m for m in payload['new_experiences'] if m['ref'] == 'memory:' + mid)
        self.assertIn('chat:first', item['user_chat_refs'])
        self.assertNotIn('chat:later', item['user_chat_refs'])
        self.assertIn('Meet on Friday.', item['excerpt'])
        self.assertEqual(add_note(chat.profile, 'relationship', 'Meet on Friday.', status='confirmed',
                                  sources=['memory:' + mid])[1], '成功')
        self.assertEqual(chat.profile.relationship_items()[0]['status'], 'confirmed')

    def test_legacy_rewrite_restores_unabridged_prose_without_a_saved_sequence(self):
        feature = self.make_feature(['2026-11-20T11:00:00+08:00'])
        original = "I mistook it for a star. " * 25 + "Then I saw the wick."
        self.events.model = lambda *a, **k: (json.dumps({'story': original}), 1, 1, 0, 'stop')
        self.assertEqual(self.save('I made a lantern.', 'Lantern')[1], '成功')
        self.events.model = self.model
        mid, = self.rows()
        self.chat_row('2026-11-20T10:00:00+08:00', 'OldPort.', 'port')
        self.model.updates = [{'id': mid, 'messages': [1], 'text': 'I went to OldPort.'}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        self.memory.brain_authority.write_event_rows(lambda db: db.execute(
            "UPDATE event_ledger SET payload_json=json_remove(payload_json,'$.version_seq') "
            "WHERE kind='event-revision'"))
        self.chat_row('2026-11-20T10:01:00+08:00', 'Station.', 'station')
        self.model.updates = [{'id': mid, 'messages': [1], 'text': 'I went to the Station.'}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        chat = Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory)
        delete_messages(chat, ['port'])
        self.assertIn('Station', self.memory.content_for(mid))
        delete_messages(chat, ['station'])
        self.open_memory(feature.budget)
        self.assertEqual(self.events.event_row_for_memory(mid)['story'], original)

    def test_withdrawing_rewrites_keeps_the_last_valid_story_and_later_stages(self):
        feature = self.make_feature(['2026-11-20T11:00:00+08:00'])
        self.assertEqual(self.save('I built the lantern.', 'Lantern')[1], '成功')
        mid, = self.rows()
        eid = self.events.event_for_memory(mid)
        original = 'I built the lantern. What stayed with me was the glow.'
        self.assertEqual(self.events.revise(eid, original), 'revised')
        chat = Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory)
        for n, place in enumerate(('OldPort', 'WestGate', 'Harbor')):
            self.chat_row(f'2026-11-20T10:0{n}:00+08:00', place, place)
            self.model.updates = [{'id': mid, 'messages': [1], 'text': 'I took the lantern to ' + place}]
            self.assertEqual(feature.run_if_due(force=True), 'written')
        delete_messages(chat, ['Harbor'])
        self.assertIn('WestGate', self.memory.content_for(mid))
        delete_messages(chat, ['OldPort'])
        self.assertIn('WestGate', self.memory.content_for(mid))
        self.model.updates = []
        self.chat_row('2026-11-20T10:05:00+08:00', 'River.', 'river')
        self.model.entries = [{'title': 'Lantern', 'text': 'River.', 'continues': mid, 'messages': [1]}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        edit_message(chat, 'WestGate', 'SouthGate.')
        self.open_memory(feature.budget)
        story = self.events.event_row_for_memory(mid)['story']
        self.assertIn(original, story)
        self.assertIn('River', story)
        self.assertNotRegex(story, 'OldPort|WestGate|Harbor')
        self.assertIn('River', self.native.invoke('memory_timeline', {'event_id': eid})[0])
        delete_messages(Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory), ['river'])
        self.assertEqual(self.events.event_row_for_memory(mid)['story'], original)

    def test_revision_rollback_does_not_revive_a_stage_moved_to_another_event(self):
        from veil.brain.storage.brain_read import read_dream_memories

        feature = self.make_feature(['2026-11-20T11:00:00+08:00'])
        self.chat_row('2026-11-20T09:00:00+08:00', 'Lantern built.', 'first')
        self.model.entries = [{'title': 'Lantern', 'text': 'Lantern built.', 'messages': [1]}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        mid, = self.rows()
        eid = self.events.event_for_memory(mid)
        self.native.invoke('recall', {'query': 'Lantern'})
        self.assertEqual(self.save('Lantern visited the museum.', 'Lantern', link_to=mid)[1], '成功')
        moved = next(s for s in self.events.stages(eid) if 'museum' in s['text'])
        self.model.entries = []
        for n, text in enumerate(('Lantern museum.', 'Lantern OldPort.')):
            self.chat_row(f'2026-11-20T10:0{n}:00+08:00', text, 'revision' + str(n))
            self.model.updates = [{'id': mid, 'messages': [1], 'text': text}]
            self.assertEqual(feature.run_if_due(force=True), 'written')
        target = self.events.split_event(eid, [moved['stage_id']], 'Museum')
        self.assertTrue(target)
        self.assertNotIn('museum', self.events.events()[eid]['story'])
        delete_messages(Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory), ['revision1'])
        self.open_memory(feature.budget)
        restored, = read_dream_memories(self.memory.brain_authority.db_path, mid)
        self.assertEqual(restored['chat_refs'], ['chat:first'])
        self.assertIn('Lantern built', restored['event_story'])
        self.assertNotRegex(restored['event_story'], 'museum|OldPort')
        self.assertEqual([s['stage_id'] for s in self.events.stages(target)], [moved['stage_id']])

    def test_withdrawing_date_keeps_the_correction_before_an_unrelated_split(self):
        from veil.brain.storage.brain_read import read_dream_memories

        feature = self.make_feature(['2026-11-20T11:00:00+08:00'])
        self.assertEqual(self.save('Meet at OldPort.', 'Trip')[1], '成功')
        recall, status, _ = self.native.invoke('recall', {'query': 'OldPort'})
        self.assertEqual(status, '成功', recall)
        mid = recall.split('[Memory ID: ')[1].split(' |')[0]
        eid = recall.split('memory_timeline event_id: ')[1].split(']')[0]
        correction = 'Meet at NewPort.'
        for minute, (message, text) in enumerate((('port', correction), ('day', 'Friday.'))):
            self.chat_row(f'2026-11-20T10:0{minute}:00+08:00', text, message)
            story = correction if message == 'port' else correction + ' Friday.'
            self.model.updates = [{'id': mid, 'messages': [1], 'text': story}]
            self.assertEqual(feature.run_if_due(force=True), 'written')

        self.native.invoke('recall', {'query': 'NewPort'})
        self.assertEqual(self.save('Shipping labels.', link_to=mid)[1], '成功')
        moved = next(s for s in self.events.stages(eid) if 'Shipping' in s['text'])
        target = self.events.split_event(eid, [moved['stage_id']], 'Shipping')
        self.assertTrue(target)
        edit_message(Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory), 'day', 'No date yet.')
        self.open_memory(feature.budget)
        body, status, _ = self.native.invoke('read_memory', {'memory_id': mid})
        self.assertEqual(status, '成功', body)
        self.assertIn(correction, json.loads(body)['text'])
        restored, = read_dream_memories(self.memory.brain_authority.db_path, mid)
        self.assertEqual(restored['event_story'], correction)
        self.assertEqual(restored['chat_refs'], ['chat:port'])
        self.assertIn('Shipping', self.events.detail(target)['story'])

    def test_a_previously_withdrawn_stage_does_not_invalidate_later_corrections(self):
        feature = self.make_feature(['2026-11-20T11:00:00+08:00'])
        self.assertEqual(self.save('Meet at OldPort.', 'Trip')[1], '成功')
        mid, = self.rows()
        chat = Chat(self.cfg, self.store, feature.budget, Mock(), memory=self.memory)
        self.chat_row('2026-11-20T09:00:00+08:00', 'Bring a map.', 'map')
        self.model.entries = [{'title': 'Trip', 'text': 'Bring a map.', 'messages': [1], 'continues': mid}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        self.assertIn('Bring a map.', self.memory.content_for(mid))
        delete_messages(chat, ['map'])
        self.model.entries = []
        for i, place in enumerate(('NewPort', 'WestGate')):
            self.chat_row(f'2026-11-20T10:0{i}:00+08:00', place, place)
            self.model.updates = [{'id': mid, 'messages': [1], 'text': 'Meet at ' + place}]
            self.assertEqual(feature.run_if_due(force=True), 'written')
        delete_messages(chat, ['WestGate'])
        self.open_memory(feature.budget)
        self.assertEqual(self.memory.content_for(mid), 'Meet at NewPort')

    def test_chat_starts_if_profile_is_corrupt_after_recovering_withdrawn_draft(self):
        self.cfg.profile = {'file': 'learned-context.json', 'learned': True}
        feature = self.make_feature(['2026-11-20T11:00:00+08:00'])
        self.chat_row('2026-11-20T10:00:00+08:00', 'Lantern.', 'first')
        self.model.entries = [{'title': 'Lantern', 'text': 'Lantern.', 'messages': [1]}]
        self.assertEqual(feature.run_if_due(force=True), 'written')
        self.store.remove_records('fake/chat.jsonl', [0])
        self.open_memory(feature.budget)
        self.assertTrue(self.memory.recovered_chat_changes)
        path = self.store.root / 'fake' / 'learned-context.sqlite3'
        raw = b'fictional invalid database'
        path.write_bytes(raw)
        output = Mock()
        self.cfg.tools['enabled'] = False
        self.cfg.tools['max_steps'] = 1
        chat = Chat(self.cfg, self.store, feature.budget, Mock(return_value=('Hello.', 1, 1, 0)),
                    memory=self.memory, output=output)
        self.assertIn('关系证据复核失败', str(output.call_args_list))
        self.assertEqual(path.read_bytes(), raw)
        chat.send('Hi.')
        self.assertIn('Hello.', [r['content'] for r in self.store.read(chat.path) if r['role'] == 'assistant'])

    def test_reordered_batch_cannot_recreate_a_deleted_entry_after_checkpoint_loss(self):
        clock = ['2026-11-20T11:00:00+08:00']
        feature = self.make_feature(clock)
        self.model.merge = False
        self.chat_row('2026-11-20T10:00:00+08:00', 'SilverHall concert.', 'first')
        self.chat_row('2026-11-20T10:03:00+08:00', 'Blue lights.', 'second')
        self.model.entries = [{'title': 'Concert', 'text': 'Blue lights at SilverHall.', 'messages': [1, 2]},
                              {'title': 'Lights', 'text': 'Blue lights.', 'messages': [2]}]
        append = self.store.append

        def interrupt(path, row):
            if path == feature.path and row.get('kind') == 'checkpoint':
                raise OSError('interrupted')
            return append(path, row)

        with patch.object(self.store, 'append', side_effect=interrupt), self.assertRaises(OSError):
            feature.run_if_due(force=True)
        mid = next(k for k, row in self.rows().items() if 'SilverHall' in row['content'])
        self.assertTrue(self.native.panel_delete(mid)[0])
        self.model.entries.reverse()
        self.assertEqual(self.make_feature(clock).run_if_due(force=True), 'skipped')
        self.assertEqual([s['text'] for s in self.events.stages()], ['Blue lights.'])

    def test_a_closed_experience_cannot_block_the_batch_forever(self):
        clock = ['2026-11-20T09:00:00+08:00']
        feature = self.make_feature(clock)
        saved = self.events.record('A fictional closed experience about the lamp.', 'Closed lamp',
                                   at='2026-11-20T09:00:00+08:00')
        event_id, memory_id = saved['event_id'], saved['memory_id']
        fixture_event_append(self.memory, 'events', {**self.events.events()[event_id], 'status': 'closed'})
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'entry', 'memory_id': memory_id, 'title': 'Closed lamp',
            'text': self.events.events()[event_id].get('story'), 'time': '2026-11-20T09:00:00+08:00'})
        for index in range(4):
            self.store.append('fake/chat.jsonl', {'message_id': f'u{index}', 'role': 'user',
                                                  'content': 'A fictional update about the closed lamp. ' + 'detail ' * 100,
                                                  'time': f'2026-11-20T10:{index * 2:02d}:00+08:00'})
            self.store.append('fake/chat.jsonl', {'message_id': f'a{index}', 'role': 'assistant',
                                                  'content': 'A fictional reply about the closed lamp. ' + 'reply ' * 100,
                                                  'time': f'2026-11-20T10:{index * 2 + 1:02d}:00+08:00'})
        clock[0] = '2026-11-20T11:00:00+08:00'
        self.assertNotIn(memory_id, feature.memory.experience_candidates([memory_id], events=True))
        fixture_event_append(self.memory, 'events', {**self.events.events()[event_id], 'status': 'open'})

        def model_while_event_closes(messages, **kwargs):
            offered = json.loads(messages[-1]['content'])['earlier_entries']
            self.assertIn(memory_id, [item['id'] for item in offered])
            fixture_event_append(self.memory, 'events', {**self.events.events()[event_id], 'status': 'closed'})
            return self.model(messages, **kwargs)

        feature.model = model_while_event_closes
        before = self.rows()[memory_id]['content']
        self.model.updates = [{'id': memory_id, 'text': 'A draft for a closed experience.'}]
        self.assertEqual(feature.run_if_due(), 'skipped')
        self.assertEqual(self.rows()[memory_id]['content'], before)
        rejected = [row for row in self.store.read('fake/experience-memory.jsonl')
                    if row.get('kind') == 'update-rejected']
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]['text'], 'A draft for a closed experience.')
        self.assertEqual(rejected[0]['reason'], 'event closed')
        checkpoint = [row for row in self.store.read('fake/experience-memory.jsonl')
                      if row.get('kind') == 'checkpoint'][-1]
        self.assertEqual(checkpoint['rejected'][0]['reason'], 'event closed')
        requests = len(self.model.requests)
        self.assertEqual(feature.run_if_due(force=True), 'not_due')   # cursor advanced; no repeated model call
        self.assertEqual(len(self.model.requests), requests)


class ScaleTests(Fixture):
    def test_a_thousand_experiences_do_not_all_go_to_the_model(self):
        now = datetime.now().astimezone()
        rows = []
        for index in range(1000):
            event_id = f'e-20261121-{index:06d}'
            rows.append({'event_id': event_id, 'title': f'Fictional experience {index}',
                         'status': 'open', 'first_at': (now - timedelta(days=30)).isoformat(),
                         'last_at': (now - timedelta(days=1)).isoformat(), 'stage_count': 1,
                         'entities': [f'word{index}', 'lamp'], 'story': f'A tiny fictional story {index}.',
                         'memory_id': None, 'dirty': False})
        # Seed the fixture in one transaction; only the subsequent save is under test.
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
            brain_events.ensure_schema(db)
            for row in rows:
                brain_events.upsert_event(db, row, commit=False, ensure=False)
            db.commit()
            brain_writer.refresh_digest(db)
        self.events.settings['investigate_rows'] = 20
        started = time.monotonic()
        result, state, _ = self.save('The thousandth and first fictional experience about the lamp.',
                                     'A new lamp experience')
        self.assertEqual(state, '成功', result)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 20, 'grouping a new save must not scan the whole library slowly')
        grouping = [request for request in self.model.requests
                    if 'new_stage' in (request[-1].get('content') or '')]
        self.assertTrue(grouping)
        payload = json.loads(grouping[-1][-1]['content'])
        self.assertLessEqual(len(payload['candidates']), 5, 'only candidates, never the whole library')
        self.assertLess(len(json.dumps(payload, ensure_ascii=False)), 30000)
        self.assertLess(sum(len(str(candidate.get('story') or '')) for candidate in payload['candidates']), 9000)


class OldAndNewTests(Fixture):
    def test_an_old_fragment_stays_readable_beside_a_new_experience(self):
        old_id = self.memory.created_id(self.memory.call('hold', {'title': 'An old lamp memory',
                                                                 'content': 'An old fragment about the lamp.'}))
        result, state, _ = self.save('A new experience about the lamp on the desk.', 'The lamp on the desk')
        self.assertEqual(state, '成功', result)
        self.assertIn('old fragment', self.memory.content_for(old_id))
        event = next(iter(self.events.events().values()))
        self.assertNotEqual(event.get('memory_id'), old_id)
        rendered, _, _ = self.events.timeline(event['event_id'])
        self.assertIn('lamp on the desk', rendered)


if __name__ == '__main__':
    unittest.main()
