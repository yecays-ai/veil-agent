"""Ticket 421 & Stage 1 continuation regressions: direct linking, standalone promotion, chat withdrawal, and concurrency."""
import json
import threading
import unittest
from datetime import datetime
from decimal import Decimal
from unittest.mock import Mock

from test_event_memory import EventFixture
from test_memory import seed_brain_memory
from test_native_memory import fixture_event_append

from veil.core.veil_agent import Character


class Fixture(EventFixture):
    def setUp(self):
        super().setUp()
        provider = {'model': 'fake', 'max_input_tokens': 60000, 'input_cny_per_million': Decimal(2),
                    'output_cny_per_million': Decimal(8), 'cached_input_cny_per_million': Decimal(1)}
        self.cfg = Character(
            'fake', 'Peter', 'fictional persona', 20, 4096, provider, 'fake',
            {'model': 'fake-embedding', 'input_cny_per_million': '0.07', 'mode': 'native',
             'events': {'enabled': True}},
            {'enabled': False, 'folder': 'data/fake/workspace', 'max_steps': 4, 'max_result_bytes': 8192},
        )
        self.open_memory(self.budget)

    def chat_row(self, when, text, message_id):
        self.store.append('fake/chat.jsonl', {'message_id': message_id, 'role': 'user',
                                              'content': text, 'time': when})


class ContinuationTests(Fixture):
    def test_ten_stages_append_directly_with_zero_llm_calls(self):
        stamp = datetime.now().astimezone().isoformat()
        self.chat_row(stamp, 'I only wanted company.', 'm1')
        receipt, status, _ = self.save('First walk.', 'Tide', sources=['chat:m1'])
        self.assertEqual(status, '成功', receipt)
        search, _, _ = self.native.invoke('recall', {'query': 'Tide'})
        mid = search.split('[Memory ID: ')[1].split(' |')[0]
        eid = search.split('event_id: ')[1].split()[0]
        for i in range(2, 11):
            receipt, status, _ = self.save(f'Walk {i}.', link_to=mid)
            self.assertEqual(status, '成功', receipt)
        read, _, _ = self.native.invoke('read_memory', {'memory_id': mid})
        body = json.loads(read)['text']
        self.assertIn('First walk.', body)
        self.assertIn('Walk 10.', body)
        line, _, _ = self.native.invoke('memory_timeline', {'event_id': eid})
        self.assertIn('of 10', line)
        self.assertIn('Walk 8.', line)

    def test_without_explicit_link_similar_experiences_are_never_auto_merged(self):
        r1, s1, _ = self.save('Bought three cat stickers.', 'Cat stickers')
        r2, s2, _ = self.save('Bought three dog stickers.', 'Cat stickers')
        self.assertEqual((s1, s2), ('成功', '成功'))
        self.assertEqual(len(self.events.events()), 2)

    def test_explicit_target_must_be_visible_and_current(self):
        self.save('The lighthouse lamp flickered.', 'Lighthouse')
        mid = next(iter(self.rows()))
        self.assertTrue(self.native.panel_archive(mid)[0])
        _, state, _ = self.native.invoke('hold', {'link_to': mid, 'content': 'Second visit.'})
        self.assertEqual(state, '被拒绝')

    def test_standalone_memory_promotes_atomically_on_link_to(self):
        seed_brain_memory(self.memory, 'legacy-standalone', 'Initial standalone note.', title='Standalone Note')
        self.assertEqual(self.native.invoke('read_memory', {'memory_id': 'legacy-standalone'})[1], '成功')
        reply, state, _ = self.native.invoke('hold', {
            'link_to': 'legacy-standalone',
            'content': 'Follow-up update arrived.',
        })
        self.assertEqual(state, '成功', reply)
        body = self.memory.content_for('legacy-standalone')
        self.assertIn('Initial standalone note.', body)
        self.assertIn('Follow-up update arrived.', body)
        eid = self.events.event_for_memory('legacy-standalone')
        self.assertIsNotNone(eid)
        self.assertEqual(len(self.events.stages(eid)), 2)

    def test_occurrence_time_and_unknown_date_preserve_stage_ordering(self):
        e1 = self.events.record('Happened earlier.', 'Timeline', at='2026-10-01T08:00:00+08:00')
        self.events.record('Unknown exact day.', 'Timeline', event_id=e1['event_id'], at=None)
        detail = self.events.detail(e1['event_id'])
        self.assertEqual(detail['first_at'], '2026-10-01T08:00:00+08:00')
        self.assertEqual(len(detail['stages']), 2)
        self.assertFalse(detail['stages'][0]['at_known'] and detail['stages'][1]['at_known'])

    def test_early_misunderstanding_and_later_correction_keep_their_order(self):
        e1 = self.events.record('Saw silence as distance.', 'Signal',
                                at='2026-11-01T10:00:00+08:00', interpretation='Needed space.')
        self.events.record('Learned she wanted company.', 'Signal', event_id=e1['event_id'],
                           at='2026-11-02T10:00:00+08:00', interpretation='Wanted company.')
        stages = self.events.stages(e1['event_id'])
        self.assertEqual([s['interpretation'] for s in stages], ['Needed space.', 'Wanted company.'])

    def test_two_saves_at_once_do_not_lose_either_stage(self):
        first = self.events.record('Initial stage.', 'Concurrent')
        eid = first['event_id']
        barrier = threading.Barrier(2)
        errors = []

        def worker(label):
            try:
                barrier.wait()
                self.events.record(f'Parallel stage {label}.', 'Concurrent', event_id=eid)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in (1, 2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.events.stages(eid)), 3)
        body = self.memory.content_for(first['memory_id'])
        self.assertIn('Parallel stage 1.', body)
        self.assertIn('Parallel stage 2.', body)

    def test_lans_manual_edit_is_not_overwritten_by_next_stage(self):
        first = self.events.record('Draft note.', 'Lan Note')
        mid = first['memory_id']
        self.assertTrue(self.native.panel_edit(mid, {'content': 'Lan hand-edited note.'})[0])
        self.native.invoke('read_memory', {'memory_id': mid})
        args = {'link_to': mid, 'content': 'Another stage.'}
        self.assertEqual(self.native.invoke('hold', args, lambda _: 'n')[1], '被拒绝')
        self.assertEqual(self.memory.content_for(mid), 'Lan hand-edited note.')
        approve = Mock(return_value='y')
        reply, state, _ = self.native.invoke('hold', args, approve)
        self.assertEqual(state, '成功', reply)
        updated = self.memory.content_for(mid)
        self.assertIn('Lan hand-edited note.', updated)
        self.assertIn('Another stage.', updated)
        approve.assert_called_once()
        self.assertIn(updated, approve.call_args.args[0])

    def test_chat_edit_and_delete_withdraw_matching_chat_sourced_stages(self):
        self.chat_row('2026-11-20T10:00:00+08:00', 'Keep this memory.', 'm-keep')
        self.chat_row('2026-11-20T10:05:00+08:00', 'Wrong detail to retract.', 'm-retract')
        e1 = self.events.record('Kept topic.', 'Shared', at='2026-11-20T10:01:00+08:00',
                                source={'kind': 'chat', 'message_ids': ['m-keep']})
        self.events.record('Retracted detail.', 'Shared', event_id=e1['event_id'],
                           at='2026-11-20T10:06:00+08:00',
                           source={'kind': 'chat', 'message_ids': ['m-retract']},
                           source_key='chat:m-retract:0')
        self.assertIn('Retracted detail.', self.memory.content_for(e1['memory_id']))

        # Editing m-retract withdraws the chat-sourced stage from the event body.
        self.events.retire_chat_drafts({'m-retract'})
        self.assertNotIn('Retracted detail.', self.memory.content_for(e1['memory_id']))
        self.assertIn('Kept topic.', self.memory.content_for(e1['memory_id']))

        # Deleting m-keep when it is the last stage withdraws the whole draft cleanly.
        e2 = self.events.record('Solo chat draft.', 'Solo', at='2026-11-20T10:02:00+08:00',
                                source={'kind': 'chat', 'message_ids': ['m-keep']},
                                source_key='chat:m-keep:0')
        self.events.retire_chat_drafts({'m-keep'})
        self.assertFalse(self.memory.refresh_visibility(e2['memory_id']))

    def test_normalized_story_is_readable_without_llm(self):
        first = self.events.record('Old covered story.', 'Legacy')
        eid, mid = first['event_id'], first['memory_id']
        fixture_event_append(self.memory, 'event-stages', {
            'stage_id': 'st-uncovered-1', 'event_id': eid,
            'at': '2026-11-22T12:00:00+08:00', 'text': 'Uncovered stage from legacy DB.',
            'state': 'committed',
        })
        row = self.events.event(eid)
        fixture_event_append(self.memory, 'events', {
            **row, 'story': 'Old covered story.\n\nUncovered stage from legacy DB.',
            'story_coverage': [first['stage_id']],
        })
        effective = self.memory.content_for(mid)
        self.assertIn('Old covered story.', effective)
        self.assertIn('Uncovered stage from legacy DB.', effective)


if __name__ == '__main__':
    unittest.main()
