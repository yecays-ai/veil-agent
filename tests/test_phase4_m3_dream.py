"""Phase 4 M3 acceptance tests: Dream nightly pass, event moves/closures, cognition updates, and recovery."""
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_event_memory import StubModel
from test_phase4_m2_memory import _ScriptedModel
from veil.brain.cognitive_consolidation import CognitiveConsolidator
from veil.brain.event_memory import CLOSED_FINISHED, is_finished, is_retired
from veil.brain.learned_context import LearnedContext
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.brain.storage.brain_events import append_ledger
from veil.core.veil_agent import Budget, Character, Chat, RequestNotSent, Store
from tests.test_learned_context import add_note


def _make_env(tmp_dir, *, now_ref=None):
    store = Store(Path(tmp_dir) / 'data')
    provider = {
        'model': 'fake',
        'max_input_tokens': 20000,
        'input_cny_per_million': Decimal(2),
        'output_cny_per_million': Decimal(8),
        'cached_input_cny_per_million': Decimal(1),
    }
    cfg = Character(
        'fake', 'Peter', 'fictional persona', 20, 1024, provider, 'fake',
        {'model': 'fake-embedding', 'input_cny_per_million': '0.07', 'mode': 'native',
         'events': {'enabled': True}, 'experience': {'day_end': '23:30'}},
        {'enabled': False, 'folder': 'data/fake/workspace', 'max_steps': 4, 'max_result_bytes': 200},
    )
    cfg.profile = {'learned': True, 'file': 'learned-context.json'}
    clock = (lambda: now_ref[0]) if now_ref is not None else None
    budget = Budget(store, clock=clock)
    memory = Memory(cfg, store, budget, Mock())
    memory.embedder = lambda: None
    profile = LearnedContext(store.root, cfg.id, {'file': 'learned-context.json'})
    return store, cfg, budget, memory, profile


def _record_user_evidence(cons, event_id, message_id, text):
    # Synthetic input only. A real hold stores the same payload via the existing ledger route.
    with closing(sqlite3.connect(cons._db_path())) as conn, conn:
        append_ledger(conn, 'stage-evidence', {
            'event_id': event_id, 'kind': 'chat', 'role': 'user',
            'message_id': message_id, 'text': text,
        })


class Phase4M3DreamTests(unittest.TestCase):
    def test_dream_accepts_observed_json_mode_marker_only(self):
        from veil.brain.cognitive_consolidation import parse_consolidation_output
        response = {'type': 'json_object', 'cognition_updates': [], 'event_moves': [], 'event_closures': []}
        self.assertEqual(parse_consolidation_output(json.dumps(response))['cognition_updates'], [])
        for unexpected in ({'type': 'other'}, {'unknown': True}):
            with self.assertRaisesRegex(ValueError, 'unexpected_or_missing_top_keys'):
                parse_consolidation_output(json.dumps({**response, **unexpected}))

    def test_dream_learns_a_routine_from_separate_experiences(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=['2026-12-04T23:45:00+08:00'])
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())
            for title, detail in [('Monday', 'At 2am she started packing orders.'),
                                  ('Friday', 'At 3am she drew a poster for the Oslo conference.')]:
                self.assertEqual(native.invoke('hold', {
                    'title': title, 'content': detail, 'why_remembered': 'Shared work session',
                })[1], '成功')

            note = 'She often works late at night.'
            cited = set()

            def dream(messages, **kwargs):
                experiences = json.loads(messages[-1]['content'])['new_experiences']
                self.assertEqual({m['title'] for m in experiences}, {'Monday', 'Friday'})
                cited.update(m['ref'] for m in experiences)
                return json.dumps({'cognition_updates': [{
                    'kind': 'rewrite', 'section': 'facts', 'text': note,
                    'reason': 'Two separate late work sessions.',
                    'evidence_refs': [m['ref'] for m in experiences],
                    'claim_status': 'evidence_backed',
                }]}), 150, 40, 0, 'stop'

            cons = CognitiveConsolidator(cfg, store, budget, dream, memory=memory,
                                         profile=profile, now_fn=budget.clock)
            cons.update_settings({'enabled': True, 'min_new_items': 1})
            result = cons.run_once(trigger='scheduled')
            self.assertTrue(result['ok'], result)
            version = profile.read_version_history()[0]
            self.assertEqual({ref for ref in version['sources'] if ref.startswith('memory:')}, cited)
            cfg.autonomy = {'daily_max_runs': 12, 'daily_budget_cny': Decimal('3')}
            for autonomy in (False, True):
                model = _ScriptedModel()
                chat = Chat(cfg, store, budget, model, memory=memory)
                self.addCleanup(chat.stop_memory_background_tasks)
                chat.send('Wake up' if autonomy else 'Hello', autonomy=autonomy)
                self.assertTrue(any(m['role'] == 'system' and 'IMPORTANT FACTS' in m['content']
                                    and note in m['content'] for m in model.calls[0]))

    def test_ending_evidence_excludes_non_assertions(self):
        from veil.brain.consolidation_state import ending_quote

        for text in ('我以为审计已经完成了', '如果审计已经完成了', '听说审计已经完成了',
                     '审计还没有完成', '审计已经完成了吗？', '审计已经完成了第一步',
                     'The issue is not resolved', 'The issue is settled?',
                     'The issue remains in progress.'):
            self.assertFalse(ending_quote(text), text)
        self.assertTrue(ending_quote('审计已经彻底完成了。'))

    def test_quiet_open_event_is_a_bounded_anchor_and_silence_cannot_close_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = ['2026-12-03T23:40:00+08:00']
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())
            for title in ('Old garden plan', 'New weather note'):
                self.assertEqual(native.invoke('hold', {
                    'title': title, 'content': title + ' remains in progress.',
                    'why_remembered': 'A shared matter',
                })[1], '成功')
            old_eid = next(iter(native.events.events()))
            cons = CognitiveConsolidator(cfg, store, budget, None, memory=memory,
                                         profile=profile, now_fn=lambda: now[0])
            values = cons.settings()
            _record_user_evidence(cons, old_eid, 'garden-progress', 'The garden plan remains in progress.')
            memories = cons._read_db_memories()
            old = next(m for m in memories if m['event_id'] == old_eid)
            batch = cons.select_batch({'processed_memories': {old['id']: old['fingerprint']},
                                       'totals': {'completed': 0}}, values)
            self.assertIn(old['id'], [m['id'] for m in batch['anchor_memories']])
            sent = cons._build_sent_batch(batch, len(batch['new_memories']), 1, 0)
            summary = {'event_moves': [], 'event_closures': [], 'rejected_ungrounded': 0}
            cons._apply_event_ops({'event_closures': [
                {'event_ref': 'event:' + old_eid, 'reason': 'Old checkpoint'},
                {'event_ref': 'event:' + old_eid, 'reason': 'It is old',
                 'evidence_ref': 'chat:garden-progress',
                 'evidence_quote': 'The garden plan remains in progress.'},
                {'event_ref': 'event:' + old_eid, 'reason': 'Fabricated completion',
                 'evidence_ref': 'chat:garden-progress',
                 'evidence_quote': 'The garden plan is completely resolved.'},
            ]}, sent, summary)
            self.assertEqual(summary['rejected_ungrounded'], 3)
            self.assertEqual(native.events.events()[old['event_id']]['status'], 'open')

    def test_one_quiet_anchor_rotates_through_even_sized_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = ['2026-12-03T23:40:00+08:00']
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            cons = CognitiveConsolidator(cfg, store, budget, None, memory=memory, profile=profile)
            memories = [
                {'id': key, 'fingerprint': f'fp-{key}', 'title': title, 'body': title, 'importance': 5,
                 'pinned': False, 'event_id': f'event-{key}', 'event_status': 'open', 'chat_refs': [],
                 'event_story': '', 'stage_count': 1, 'meaning': '', 'why_remembered': '',
                 'created': now[0], 'last_active': now[0], 'deliveries': 0}
                for key, title in [('a', 'Garden path'), ('b', 'Coat repair'), ('c', 'A new telescope')]
            ]
            known = {m['id']: m['fingerprint'] for m in memories[:2]}
            with patch.object(cons, '_read_db_memories', return_value=memories):
                batches = [cons.select_batch({'processed_memories': known, 'totals': {'completed': i}},
                                             {**cons.settings(), 'max_anchor_memories': 1}) for i in (0, 1)]
            self.assertEqual({b['anchor_memories'][0]['id'] for b in batches}, set(known))
            self.assertNotEqual(batches[0]['batch_key'], batches[1]['batch_key'])

    def test_payload_trimming_keeps_an_anchor_before_extra_new_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = ['2026-12-03T23:40:00+08:00']
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            cons = CognitiveConsolidator(cfg, store, budget, None, memory=memory, profile=profile)
            sample = {'id': 'old', 'fingerprint': 'old-fp', 'title': 'A past conversation',
                      'body': 'We talked about the garden and agreed on a plan.',
                      'created': '2026-11-01T10:00:00+08:00', 'importance': 5,
                      'pinned': False, 'deliveries': 0, 'distinct_days': 0,
                      'why_remembered': 'Shared plan', 'meaning': '', 'event_id': 'event-old',
                      'stage_count': 1, 'event_story': '', 'chat_refs': []}
            batch = {'new_memories': [{**sample, 'id': f'new{i}', 'event_id': f'event-new{i}'}
                                      for i in range(4)],
                     'anchor_memories': [sample], 'autonomy_items': [],
                     'existing_cognition': cons._existing_cognition_snapshot()}
            old_text = 'A long relationship item. ' * 12
            batch['existing_cognition']['relationship_items'] = [
                {'id': 'relationship-item', 'text': old_text, 'status': 'confirmed', 'source': 'character',
                 'locked': False},
            ]
            from veil.chat.request_context import request_byte_size
            payload = cons._build_payload(batch, new_limit=2)
            self.assertEqual(payload['existing_cognition']['relationship'][0]['text'], old_text)
            limit = request_byte_size([{'role': 'system', 'content': 'dream'},
                                       {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False,
                                                                            allow_nan=False)}])
            _, _, error, sent = cons._fit_messages('dream', batch, limit)
            self.assertEqual(error, '')
            self.assertEqual(len(sent['anchor_memories']), 1)
            self.assertEqual(len(sent['new_memories']), 2)

    def test_missed_night_is_context_for_the_next_dream_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = datetime.now(timezone(timedelta(hours=8))).date()
            today = previous + timedelta(days=1)
            now = [f'{previous}T21:00:00+08:00']
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())
            _, status, _ = native.invoke('hold', {
                'title': 'The fictional lake lamp',
                'content': 'We noticed a small light at the lake and wrote down the date.',
                'why_remembered': 'A quiet moment',
            })
            self.assertEqual(status, '成功')
            calls = []
            def dream(messages, **kwargs):
                calls.append(json.loads(messages[-1]['content']))
                return '{"cognition_updates":[]}', 120, 20, 0, 'stop'
            cons = CognitiveConsolidator(cfg, store, budget, dream, memory=memory,
                                         profile=profile, now_fn=lambda: now[0])
            cons.update_settings({'enabled': True, 'min_new_items': 1})
            now[0] = f'{today}T08:30:00+08:00'
            self.assertEqual(cons.run_once(trigger='scheduled')['reason'], 'outside_dream_window')
            self.assertEqual(calls, [])
            now[0] = f'{today}T23:30:00+08:00'
            batch = cons.select_batch(cons._load_state(), cons.settings())
            self.assertIsNone(cons._previous_night_note({'last_success_at': f'{previous}T23:45:00+08:00'}, batch))
            self.assertIsNone(cons._previous_night_note({}, {'new_memories': [], 'autonomy_items': []}))
            cons._append_run({'started_at': f'{previous}T23:45:00+08:00',
                              'status': 'budget_exhausted'})
            self.assertIn('budget', cons._previous_night_note({}, batch)['summary'])
            (Path(tmp) / cons.runs_path()).unlink(missing_ok=True)
            result = cons.run_once(trigger='scheduled')
            self.assertEqual(result['status'], 'completed', result)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]['previous_night']['date'], previous.isoformat())
            self.assertIn('memory budget was unavailable', calls[0]['previous_night']['summary'])

    def test_rewrite_conflict_keeps_material_for_next_scheduled_dream(self):
        with tempfile.TemporaryDirectory() as tmp:
            day = datetime.now(timezone(timedelta(hours=8))).date()
            now = [f'{day}T23:40:00+08:00']
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())
            _, status, _ = native.invoke('hold', {
                'title': 'The paper lighthouse',
                'content': 'Lan asked me to listen before helping to repair the lamp.',
                'why_remembered': 'I was too quick to start fixing it.',
            })
            self.assertEqual(status, '成功')
            event_id = next(iter(native.events.events()))
            evidence = f'event:{event_id}'
            old = 'Ask before making changes.'
            edited = 'Give Lan time to finish what she is saying.'
            insight = 'Sometimes company is all she wants.'
            profile.save_section('growth', old)
            calls = []

            def dream(messages, **kwargs):
                payload = json.loads(messages[-1]['content'])
                calls.append(payload)
                existing = payload['existing_cognition']['growth']
                if len(calls) == 1:
                    profile.save_section('growth', edited)
                return json.dumps({'cognition_updates': [{
                    'kind': 'rewrite', 'section': 'growth',
                    'text': existing + '\n\n' + insight,
                    'reason': 'The paper lighthouse conversation changed my understanding.',
                    'evidence_refs': [evidence],
                }]}), 120, 20, 0, 'stop'

            cons = CognitiveConsolidator(cfg, store, budget, dream, memory=memory,
                                         profile=profile, now_fn=lambda: now[0])
            cons.update_settings({'enabled': True, 'min_new_items': 1, 'interval_hours': 24,
                                  'max_runs_per_day': 2})

            first = cons.run_once(trigger='scheduled')
            self.assertIn('Section changed since the request',
                          first['results']['cognition_updates'][0]['message'])
            self.assertEqual(profile.status()['sections']['growth']['text'], edited)
            self.assertEqual(cons.run_once(trigger='scheduled')['reason'], 'interval_not_elapsed')
            self.assertEqual(len(calls), 1)

            now[0] = f'{day + timedelta(days=1)}T23:40:00+08:00'
            second = cons.run_once(trigger='scheduled')
            self.assertEqual(second['status'], 'completed', second)
            self.assertEqual(second['results']['cognition_updates'][0]['governance_outcome'], 'accepted')
            self.assertEqual(len(calls), 2)
            self.assertIn(evidence, [item['event_ref'] for item in calls[1]['new_experiences']])
            self.assertEqual(profile.status()['sections']['growth']['text'], edited + '\n\n' + insight)

    def test_dream_does_not_silently_drop_later_event_actions(self):
        from veil.brain.cognitive_consolidation import parse_consolidation_output
        moves = [{'memory_ref': f'memory:{i}', 'to_event_ref': 'event:destination', 'reason': 'continues'}
                 for i in range(6)]
        closures = [{'event_ref': f'event:{i}', 'evidence_ref': f'chat:{i}',
                     'evidence_quote': 'The issue is settled.', 'reason': 'settled'} for i in range(6)]
        result = parse_consolidation_output(json.dumps({
            'cognition_updates': [], 'event_moves': moves, 'event_closures': closures,
        }))
        self.assertEqual(result['event_moves'], moves)
        self.assertEqual(result['event_closures'], closures)

    def test_dream_uses_live_stage_quote_to_find_and_continue_an_old_event(self):
        for action in ('forward', 'recall', 'reverse', 'single_slot'):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                now = ['2026-12-13T23:40:00+08:00']
                store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
                native = NativeMemoryTools(memory, 8192, model=StubModel())
                events = native.events
                calls = []
                source = 'The Zurich observatory copper key has the celestial stamp; it is safely in my blue envelope.'

                def model(messages, **kwargs):
                    data = json.loads(messages[-1]['content'])
                    calls.append(data)
                    if action == 'recall':
                        return '{"cognition_updates":[]}', 120, 20, 0, 'stop'
                    item, = data['new_experiences']
                    self.assertEqual(item['source_chat']['text'], source)
                    target = data['related_past_anchors'][0]
                    if action == 'single_slot':
                        self.assertEqual([a['title'] for a in data['related_past_anchors']],
                                         [fallback[0]['title']])
                        return '{"cognition_updates":[]}', 120, 20, 0, 'stop'
                    self.assertEqual(target['title'], 'Zurich copper key celestial stamp')
                    self.assertLess(target['event_first_at'], item['event_first_at'])
                    self.assertEqual(len(data['related_past_anchors']), 4)
                    self.assertTrue({a['title'] for a in fallback[:2]} <=
                                    {a['title'] for a in data['related_past_anchors']})
                    self.assertIn('Oslo poster 5', [a['title'] for a in data['related_past_anchors']])
                    self.assertNotIn(item['source_chat']['ref'], item['user_chat_refs'])
                    return json.dumps({'cognition_updates': [{
                        'kind': 'rewrite', 'section': 'growth',
                        'text': 'I should check where a key went before assuming it is gone.',
                        'evidence_refs': [item['source_chat']['ref']], 'reason': 'Avery gave the actual location.',
                    }], 'event_moves': [
                        {'memory_ref': target['ref'] if action == 'reverse' else item['ref'],
                         'to_event_ref': item['event_ref'] if action == 'reverse' else target['event_ref'],
                         'story': 'I was wrong about the copper key. She kept it safe in her blue envelope.',
                         'reason': 'She corrected the earlier whereabouts of that same key.'}
                    ]}), 120, 20, 0, 'stop'

                try:
                    old = events.record('The Zurich observatory copper key had vanished.',
                                        'Zurich copper key celestial stamp', at='2026-11-21T20:00:00+08:00',
                                        interpretation='I assumed that the key was gone.')['event_id']
                    for i in range(6):
                        linked = events.record(f'Oslo workshop safety poster missing lantern {i}.',
                                               f'Oslo poster {i}', at=f'2026-11-{22+i:02}T20:00:00+08:00',
                                               importance=9)['event_id']
                    cons = CognitiveConsolidator(cfg, store, budget, model, memory=memory, profile=profile,
                                                 now_fn=lambda: now[0])
                    cons.update_settings({'enabled': True, 'min_new_items': 1, 'max_anchor_memories': 4})
                    state = cons._load_state()
                    state['processed_memories'] = {m['id']: m['fingerprint'] for m in cons._read_db_memories()}
                    state['totals']['completed'] = 2
                    cons._save_state(state)
                    when = '2026-12-13T21:10:00+08:00'
                    row = {'role': 'user', 'message_id': 'z-key-source', 'content': source, 'time': when}
                    store.append(f'{cfg.id}/chat.jsonl', row)
                    short = [f'a-ack-{i}' for i in range(7)]
                    for mid in short:
                        store.append(f'{cfg.id}/chat.jsonl', {**row, 'message_id': mid, 'content': '嗯。'})
                    saved = events.record('In Oslo we talked about a correction to a missing copper key.',
                                          'Oslo key correction', at=when,
                                          interpretation='I was relieved and embarrassed.',
                                          source={'kind': 'chat', 'message_ids': ['z-key-source', *short]})
                    self.assertNotEqual(saved['event_id'], old)
                    native.sidecar.link(events.events()[saved['event_id']]['memory_id'],
                                        events.events()[linked]['memory_id'])
                    with patch.object(cons, '_source_chats', return_value={}):
                        fallback = cons.select_batch(cons._load_state(), cons.settings())['anchor_memories']
                    if action == 'single_slot':
                        cons.update_settings({'max_anchor_memories': 1})
                        with patch.object(cons, '_source_chats', return_value={}):
                            for completed in range(len(state['processed_memories'])):
                                state['totals']['completed'] = completed
                                fallback = cons.select_batch(state, cons.settings())['anchor_memories']
                                if fallback[0]['event_id'] != old:
                                    break
                        self.assertNotEqual(fallback[0]['event_id'], old)
                        cons._save_state(state)
                    if action == 'recall':
                        (store.root / cfg.id / 'chat.jsonl').write_text(
                            json.dumps({**row, 'recalled': True}) + '\n', encoding='utf-8')
                    out = cons.run_once(trigger='scheduled')
                    self.assertTrue(out['ok'], out)
                    self.assertEqual(len(calls), 1)
                    if action == 'recall':
                        self.assertNotIn('source_chat', calls[0]['new_experiences'][0])
                        self.assertTrue(calls[0]['related_past_anchors'])
                        self.assertEqual(len(events.stages(old)), 1)
                    elif action == 'single_slot':
                        self.assertEqual(len(events.stages(old)), 1)
                    elif action == 'reverse':
                        self.assertEqual(out['results']['event_moves'][0]['outcome'], 'would_reverse_timeline')
                        self.assertEqual(len(events.stages(old)), 1)
                        self.assertEqual(len(events.stages(saved['event_id'])), 1)
                        self.assertIsNotNone(events.detail(old))
                    else:
                        self.assertEqual(out['results']['rejected_ungrounded'], 0)
                        self.assertEqual(out['results']['cognition_updates'][0]['governance_outcome'], 'accepted')
                        self.assertEqual(out['results']['event_moves'][0]['outcome'], 'moved')
                        self.assertEqual(len(events.stages(old)), 2)
                        timeline, status, _ = native.invoke('memory_timeline', {'event_id': old})
                        self.assertEqual(status, '成功')
                        self.assertIn('I assumed that the key was gone.', str(timeline))
                        self.assertIn('I was relieved and embarrassed.', str(timeline))
                        self.assertIn('[chat:z-key-source]', str(timeline))
                        self.assertTrue(events.detail(old)['versions'])
                finally:
                    memory.__exit__(None, None, None)

    def test_dream_revises_one_shown_memory_without_creating_a_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [datetime.now(timezone(timedelta(hours=8))).date().isoformat() + 'T23:40:00+08:00']
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())
            native.invoke('hold', {'title': 'Quiet walk', 'content': 'I thought she wanted advice.',
                                   'why_remembered': 'I kept offering ideas.'})
            seen = []
            revised = 'I misunderstood. She wanted company on that walk.'

            def dream(messages, **kwargs):
                self.assertIn('event_revisions', messages[0]['content'])
                item = json.loads(messages[-1]['content'])['new_experiences'][0]
                seen.append(item)
                return json.dumps({'cognition_updates': [], 'event_revisions': [
                    {'memory_ref': item['ref'], 'story': revised, 'reason': 'I changed my mind.'}
                ]}), 120, 20, 0, 'stop'

            cons = CognitiveConsolidator(cfg, store, budget, dream, memory=memory,
                                         profile=profile, now_fn=lambda: now[0])
            cons.update_settings({'enabled': True, 'min_new_items': 1})
            result = cons.run_once(trigger='scheduled')
            self.assertTrue(seen, result)
            item = seen[0]
            self.assertEqual(cons.recent_runs()[0]['results']['event_revisions'],
                             [{'memory_ref': item['ref'], 'outcome': 'revised'}])
            read, _, _ = native.invoke('memory_read', {'memory_id': item['memory_id']})
            self.assertIn(revised, read, result)
            timeline, _, _ = native.invoke('memory_timeline', {'event_id': item['event_ref'][6:]})
            self.assertIn('of 1', timeline)
            self.assertIn('I thought she wanted advice.', timeline)

    def test_nightly_noop_completes_without_retrying_same_night(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = ['2026-12-03T23:40:00+08:00']
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())
            _, st, _ = native.invoke('hold', {
                'title': 'Quiet walk',
                'content': 'On Dec 3 we walked by the river and talked about winter.',
                'why_remembered': 'Nice evening',
            })
            self.assertEqual(st, '成功')

            calls = []

            def noop_model(messages, **kwargs):
                calls.append(messages)
                return json.dumps({
                    'cognition_updates': [],
                    'event_moves': [],
                    'event_closures': [],
                }), 120, 20, 0, 'stop'

            cons = CognitiveConsolidator(
                cfg, store, budget, noop_model, memory=memory, profile=profile, now_fn=lambda: now[0],
            )
            cons.update_settings({'enabled': True, 'min_new_items': 1, 'interval_hours': 24, 'max_runs_per_day': 2})

            now[0] = '2026-12-03T16:00:00+08:00'
            self.assertEqual(cons.run_once(trigger='scheduled')['reason'], 'outside_dream_window')
            self.assertEqual(calls, [])
            now[0] = '2026-12-03T23:40:00+08:00'
            state = cons._load_state()
            state['experience_candidates'] = [{'id': 'legacy-p7', 'status': 'confirmed',
                                               'guidance': 'A historical note to keep out of Dream.'}]
            cons._save_state(state)
            first = cons.run_once(trigger='scheduled')
            self.assertTrue(first['ok'], first)
            self.assertEqual(first['status'], 'completed')
            self.assertEqual(len(calls), 1)
            self.assertNotIn('experience_candidates', calls[0][0]['content'])
            payload = json.loads(calls[0][-1]['content'])
            self.assertNotIn('existing_experience_candidates', payload)
            self.assertNotIn('experience_feedback', payload)
            self.assertNotIn('legacy-p7', json.dumps(payload))
            self.assertEqual(cons._load_state()['experience_candidates'][0]['id'], 'legacy-p7')

            # Same night (later before next day_end): does not retry.
            now[0] = '2026-12-04T02:00:00+08:00'
            second = cons.run_once(trigger='scheduled')
            self.assertEqual(second['status'], 'skipped')
            self.assertEqual(second['reason'], 'interval_not_elapsed')
            self.assertEqual(len(calls), 1)

            # Next night after day_end (23:30) with new material: gets one new chance.
            _, st2, _ = native.invoke('hold', {
                'title': 'Oslo call',
                'content': 'On Dec 4 we discussed the Oslo conference schedule.',
                'why_remembered': 'Schedule',
            })
            self.assertEqual(st2, '成功')
            now[0] = '2026-12-04T23:45:00+08:00'
            third = cons.run_once(trigger='scheduled')
            self.assertTrue(third['ok'], third)
            self.assertEqual(len(calls), 2)

    def test_dream_relates_event_updates_cognition_and_preserves_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = ['2026-12-03T23:40:00+08:00']
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())

            # Old event & initial understanding.
            r1, s1, _ = native.invoke('hold', {
                'title': 'Project plan',
                'content': 'On Dec 1 I thought Lan wanted the long report first.',
                'why_remembered': 'Plan',
            })
            self.assertEqual(s1, '成功', r1)
            old_eid = next(iter(native.events.events()))
            old_mid = native.events.events()[old_eid]['memory_id']
            revised_story = 'I thought Lan wanted the long report first. What mattered to me was not leaving her waiting.'
            self.assertTrue(native.events.revise(old_eid, revised_story))

            # Later separate memory that actually continues the same matter.
            r2, s2, _ = native.invoke('hold', {
                'title': 'Oslo conference follow-up',
                'content': 'On Dec 3 after the Oslo conference Lan said she actually prefers a short summary before any report.',
                'why_remembered': 'Clarified preference',
            })
            self.assertEqual(s2, '成功', r2)
            new_eid = [eid for eid in native.events.events() if eid != old_eid][0]
            new_mid = native.events.events()[new_eid]['memory_id']

            stage, = native.events.stages(new_eid)
            native.events._save_event_row('event-stages',
                         {**stage, 'stage_id': 's-recovered-old', 'state': 'superseded'})

            # Pre-fill growth with one Lan-authored line + one Peter-authored line.
            lan_line = 'Never guess Lan preferences without asking.'
            peter_old = 'I thought Lan always wanted long detailed reports upfront.'
            profile.save_section('growth', lan_line)
            self.assertEqual(add_note(profile, 'growth', peter_old)[1], '成功')

            revised = 'I had it backwards. She wanted a short summary first so she could follow the report.'
            def dream_model(messages, **kwargs):
                payload = json.loads(messages[-1]['content'])
                visible = payload['new_experiences'] + payload['related_past_anchors']
                old = next(m for m in visible if m['excerpt'] == revised_story)
                new = next(m for m in visible if 'Oslo' in m['excerpt'])
                return json.dumps({
                    'cognition_updates': [
                        {
                            'kind': 'rewrite',
                            'section': 'growth',
                            'text': lan_line + '\n\nLan prefers a short summary first, then details if needed.',
                            'reason': 'Dec 3 follow-up changed my understanding.',
                            'evidence_refs': [f'memory:{new_mid}'],
                            'claim_status': 'evidence_backed',
                        },
                    ],
                    'event_moves': [
                        {
                            'memory_ref': new['ref'],
                            'to_event_ref': old['event_ref'],
                            'story': revised,
                            'reason': 'Both are about how Lan wants project updates.',
                        },
                    ],
                    'event_closures': [],
                }), 150, 40, 0, 'stop'

            cons = CognitiveConsolidator(
                cfg, store, budget, dream_model, memory=memory, profile=profile, now_fn=lambda: now[0],
            )
            cons.update_settings({'enabled': True, 'min_new_items': 1})
            out = cons.run_once(trigger='scheduled')
            self.assertTrue(out['ok'], out)
            self.assertEqual(out['results']['event_moves'][0]['outcome'], 'moved')

            # New understanding enters next-turn chat context; Lan-authored line is preserved.
            ctx = profile.context() or ''
            self.assertIn('Lan prefers a short summary first', ctx)
            self.assertIn(lan_line, ctx)
            self.assertNotIn(peter_old, ctx)
            chat_model = _ScriptedModel('Short version first.')
            chat = Chat(cfg, store, budget, chat_model, memory=memory)
            self.addCleanup(chat.stop_memory_background_tasks)
            chat.send('How should we start the next project update?')
            request = '\n'.join(m['content'] for m in chat_model.calls[-1] if isinstance(m.get('content'), str))
            self.assertIn('Lan prefers a short summary first', request)
            self.assertNotIn(peter_old, request)

            # Old stage & original wording are preserved in the event timeline.
            self.assertEqual(len(native.events.stages(old_eid)), 2)
            timeline_res, tl_status, _ = native.invoke('memory_timeline', {'event_id': old_eid})
            self.assertEqual(tl_status, '成功')
            self.assertIn('long report first', timeline_res)
            self.assertIn('short summary', timeline_res)
            detail = native.events.detail(old_eid)
            self.assertEqual(revised, detail['story'])
            self.assertIn(revised_story, [version['old_story'] for version in detail['versions']])
            # Duplicate source is archived through the same transaction and is not a cold event.
            old_shell = native.events.events()[new_eid]
            self.assertEqual(old_shell['status'], 'merged')
            self.assertTrue(memory.is_archived(new_mid))
            self.assertEqual(native.events.attach_memory(new_mid, old_eid), 'already')
            self.assertTrue(is_retired(old_shell))
            self.assertFalse(is_finished(old_shell))

            # Locked memory cannot be moved in Dream.
            r3, s3, _ = native.invoke('hold', {
                'title': 'Oslo locked note',
                'content': 'Locked note about Oslo.',
                'why_remembered': 'Locked',
            })
            self.assertEqual(s3, '成功', r3)
            locked_eid = [eid for eid in native.events.events() if eid not in (old_eid, new_eid)][0]
            locked_mid = native.events.events()[locked_eid]['memory_id']
            native.sidecar.set_locked(locked_mid, True)
            self.assertEqual(cons._dream_events().attach_memory(locked_mid, old_eid, why='try locked'), 'locked')

    def test_dream_does_not_replace_a_correction_hidden_by_the_old_story(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = ['2026-12-03T23:40:00+08:00']
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())
            self.assertEqual(native.invoke('hold', {
                'title': 'The report', 'content': 'She wanted the long report.',
            })[1], '成功')
            target, = native.events.events().values()
            mid = target['memory_id']
            self.assertEqual(native.invoke('breath_search', {'query': 'report'})[1], '成功')
            corrected = 'I learned she wanted the summary instead.'
            # Simulate a pre-fix trace: only the projection was updated.
            memory.brain_authority.call('trace', {
                'bucket_id': mid, 'content': corrected, 'edit_reason': 'Correct my misunderstanding',
            })
            self.assertEqual(memory.content_for(mid, refresh=True), corrected)
            self.assertEqual(native.events.events()[target['event_id']]['story'], 'She wanted the long report.')
            self.assertEqual(native.invoke('hold', {
                'title': 'Oslo conference', 'content': 'I followed up at the Oslo conference.',
            })[1], '成功')

            def dream_model(messages, **kwargs):
                payload = json.loads(messages[-1]['content'])
                visible = payload['new_experiences'] + payload['related_past_anchors']
                old = next(m for m in visible if m['ref'] == 'memory:' + mid)
                new = next(m for m in visible if 'Oslo' in m['excerpt'])
                self.assertNotIn(corrected, old['excerpt'])
                return json.dumps({'cognition_updates': [], 'event_moves': [{
                    'memory_ref': new['ref'], 'to_event_ref': old['event_ref'],
                    'reason': 'Same report', 'story': 'I believed she wanted the long report.',
                }]}), 1, 1, 0, 'stop'

            cons = CognitiveConsolidator(
                cfg, store, budget, dream_model, memory=memory, profile=profile, now_fn=lambda: now[0],
            )
            cons.update_settings({'enabled': True, 'min_new_items': 1})
            result = cons.run_once(trigger='scheduled')
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['results']['event_moves'][0]['outcome'], 'needs_full_revision')
            self.assertEqual(memory.content_for(mid, refresh=True), corrected)
            self.assertEqual(len(native.events.visible_events()), 2)

    def test_closed_finished_event_is_cold_in_auto_recall_but_searchable_on_demand(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = ['2026-12-03T23:40:00+08:00']
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())

            r1, s1, _ = native.invoke('hold', {
                'title': 'Old router setup',
                'content': 'On Nov 20 we fixed the old router DNS issue completely.',
                'why_remembered': 'Resolved',
            })
            self.assertEqual(s1, '成功', r1)
            eid = next(iter(native.events.events()))
            mid = native.events.events()[eid]['memory_id']

            ref = 'router-finished'
            quote = 'The router issue is completely settled.'

            def close_model(messages, **kwargs):
                payload = json.loads(messages[-1]['content'])
                self.assertEqual(payload['new_experiences'][0]['ending_evidence'], {f'chat:{ref}': quote})
                return json.dumps({
                    'cognition_updates': [],
                    'event_moves': [],
                    'event_closures': [
                        {'event_ref': f'event:{eid}', 'evidence_ref': f'chat:{ref}',
                         'evidence_quote': quote, 'reason': quote},
                    ],
                }), 120, 25, 0, 'stop'

            cons = CognitiveConsolidator(
                cfg, store, budget, close_model, memory=memory, profile=profile, now_fn=lambda: now[0],
            )
            cons.update_settings({'enabled': True, 'min_new_items': 1})
            _record_user_evidence(cons, eid, ref, quote)
            chat_path = store.root / cfg.id / 'chat.jsonl'
            chat_row = {'message_id': ref, 'role': 'user', 'content': quote}
            batch = cons.select_batch(cons._load_state(), cons.settings())
            proposal = {'event_closures': [{'event_ref': f'event:{eid}', 'evidence_ref': f'chat:{ref}',
                'evidence_quote': quote, 'reason': quote}]}
            for current_chat in ({**chat_row, 'recalled': True},
                                 {**chat_row, 'content': 'The router issue is still open.'},
                                 chat_row):
                chat_path.write_text(json.dumps(current_chat) + '\n', encoding='utf8')
                if current_chat == chat_row:
                    # Canonical text remains exact, but a newer event-side status supersedes it.
                    _record_user_evidence(cons, eid, 'router-back', 'The router issue is happening again.')
                summary = {'event_moves': [], 'event_closures': [], 'rejected_ungrounded': 0}
                cons._apply_event_ops(proposal, batch, summary)
                self.assertEqual(summary['event_closures'][0]['outcome'], 'stale')
                self.assertEqual(native.events.events()[eid]['status'], 'open')
            _record_user_evidence(cons, eid, ref, quote)
            out = cons.run_once(trigger='scheduled')
            self.assertTrue(out['ok'], out)
            self.assertEqual(out['results']['event_closures'][0]['outcome'], 'closed')

            ev = native.events.events()[eid]
            self.assertEqual(ev['status'], 'closed')
            self.assertEqual(ev.get('closed_reason'), CLOSED_FINISHED)
            self.assertTrue(is_finished(ev))
            self.assertFalse(is_retired(ev))
            self.assertFalse(memory.is_archived(mid))

            # Ordinary chat automatic recall does NOT surface the finished event.
            memory.opening = f'[bucket_id:{mid}]\nOn Nov 20 we fixed the old router DNS issue completely.'
            recalled = memory.context('router DNS')
            self.assertFalse(any(mid in blk['content'] for blk in recalled), recalled)

            self.assertIn(eid, [event['event_id'] for event in native.events.visible_events()])
            # Direct search / memory_read / memory_timeline still find it with story & stages intact.
            search_res, search_st, _ = native.invoke('breath_search', {'query': 'router DNS'})
            self.assertEqual(search_st, '成功')
            self.assertIn(mid, search_res)
            self.assertIn('fixed the old router DNS issue', search_res)

            found_event = search_res.split('memory_timeline event_id: ', 1)[1].split(']', 1)[0]
            self.assertEqual(eid, found_event)
            tl_res, tl_st, _ = native.invoke('memory_timeline', {'event_id': found_event})
            self.assertEqual(tl_st, '成功')
            self.assertIn('fixed the old router DNS issue', tl_res)

            # A pending stage recovered after an interruption is still a new development.
            native.events._save_event_row('event-stages', {
                'stage_id': 's-dream-pending', 'event_id': eid, 'state': 'pending',
                'at': '2026-12-04T00:00:00+08:00', 'text': 'The router DNS blinked again.',
                'event_row': ev,
            })
            self.assertEqual(native.events.retry_pending(), 1)
            self.assertEqual(len(native.events.stages(eid)), 2)
            reopened_ev = native.events.events()[eid]
            self.assertEqual(reopened_ev['status'], 'open')
            self.assertNotIn('closed_reason', reopened_ev)
            native.sidecar.lan_edited(mid)
            self.assertEqual(cons._dream_events().close_event(eid, 'Try to close after an edit'), 'edited')
            self.assertFalse(is_finished(native.events.events()[eid]))

    def test_invalid_model_configuration_finishes_run_without_dispatch(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=['2026-12-03T23:40:00+08:00'])
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())
            native.invoke('hold', {'title': 'Morning coffee', 'content': 'Lan tried a new pour-over bean.',
                                   'why_remembered': 'Daily life'})
            cfg.models = SimpleNamespace(blocked=True)
            model = Mock()
            cons = CognitiveConsolidator(cfg, store, budget, model, memory=memory, profile=profile)
            cons.update_settings({'enabled': True, 'min_new_items': 1})
            failed = cons.run_once(force=True)
            self.assertEqual(failed['reason'], 'model_unavailable')
            self.assertIsNone(cons._load_state()['in_flight'])
            self.assertEqual(cons._load_state()['runs_today'], 0)
            model.assert_not_called()

    def test_failure_and_apply_interruption_follow_m1_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = ['2026-12-03T23:40:00+08:00']
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())
            _, st, _ = native.invoke('hold', {
                'title': 'Morning coffee',
                'content': 'On Dec 3 Lan tried a new pour-over bean.',
                'why_remembered': 'Daily life',
            })
            self.assertEqual(st, '成功')
            mid = next(iter(native.events.events().values()))['memory_id']

            # 1. RequestNotSent releases reservation and sets failure backoff (not treated as completed).
            def fail_model(messages, **kwargs):
                raise RequestNotSent('offline')

            cons = CognitiveConsolidator(
                cfg, store, budget, fail_model, memory=memory, profile=profile, now_fn=lambda: now[0],
            )
            cons.update_settings({'enabled': True, 'min_new_items': 1})
            failed = cons.run_once(trigger='scheduled')
            self.assertFalse(failed['ok'])
            self.assertEqual(failed['reason'], 'request_not_sent')
            self.assertEqual(failed['cost_cny'], 0.0)

            # 2. Apply failure preserves pending_commit and resumes at ¥0 without re-calling the model.
            model_calls = []

            def ok_model(messages, **kwargs):
                model_calls.append(messages)
                return json.dumps({
                    'cognition_updates': [
                        {
                            'kind': 'rewrite',
                            'section': 'facts',
                            'text': 'Lan likes trying new pour-over coffee beans.',
                            'reason': 'Observed on Dec 3.',
                            'evidence_refs': [f'memory:{mid}'],
                            'claim_status': 'evidence_backed',
                        },
                    ],
                    'event_moves': [],
                    'event_closures': [],
                }), 120, 30, 0, 'stop'

            cons2 = CognitiveConsolidator(
                cfg, store, budget, ok_model, memory=memory, profile=profile, now_fn=lambda: now[0],
            )
            with patch.object(cons2, '_apply_outputs', side_effect=RuntimeError('disk glitch')):
                interrupted = cons2.run_once(trigger='scheduled', force=True)
            self.assertFalse(interrupted['ok'])
            self.assertEqual(interrupted['status'], 'apply_failed')
            self.assertEqual(len(model_calls), 1)

            resumed = cons2.run_once(trigger='scheduled', force=True)
            self.assertTrue(resumed['ok'], resumed)
            self.assertEqual(resumed['cost_cny'], 0.0)
            self.assertTrue(resumed['resumed_from_pending_commit'])
            self.assertEqual(len(model_calls), 1)
            self.assertIn('pour-over coffee beans', profile.context() or '')

    def test_dream_writes_new_revises_and_merges_relationship_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = ['2026-12-03T23:40:00+08:00']
            store, cfg, budget, memory, profile = _make_env(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())
            _, state, _ = native.invoke('hold', {
                'title': 'A shared preference',
                'content': 'On Dec 3 Lan said she prefers a short summary before the long report.',
                'why_remembered': 'A preference that changed',
            })
            self.assertEqual('成功', state)
            new_event = next(iter(native.events.events()))
            new_mid = native.events.events()[new_event]['memory_id']
            for text in ('旧关系甲：她喜欢先看短摘要。', '旧关系乙：她不喜欢被追问行程。',
                         '旧关系丙：她忙的时候不要连发消息。', '旧关系丁：重要的事当面说。'):
                _, state, _ = add_note(profile, 'relationship', text, status='uncertain')
                self.assertEqual('成功', state, text)
            protected = 'Lan 锁定的关系约定：不要改这一条。'
            profile.save_relationship(profile.read()['relationship']['items'] + [{
                'id': 'lan-locked', 'text': protected, 'status': 'confirmed', 'locked': True,
                'sources': [f'memory:{new_mid}'],
            }])

            def dream_model(messages, **kwargs):
                payload = None
                for message in messages:
                    content = message.get('content')
                    if isinstance(content, str) and '"existing_cognition"' in content:
                        try:
                            payload = json.loads(content)
                        except ValueError:
                            pass
                relationship = payload['existing_cognition']['relationship']
                ref = payload['new_experiences'][0]['ref']
                protected_row = next(row for row in relationship if row['text'] == protected)
                self.assertTrue(protected_row['locked'])
                self.assertEqual(protected_row['sources'], [ref])
                by_text = {row['text']: row['id'] for row in relationship}
                revisable = next(value for text, value in by_text.items() if '旧关系甲' in text)
                merged = next(value for text, value in by_text.items() if '旧关系丙' in text)
                retired = next(value for text, value in by_text.items() if '旧关系丁' in text)
                return json.dumps({
                    'cognition_updates': [
                        {'kind': 'revision', 'section': 'relationship', 'text': '不应保存的改动。',
                         'replace_id': protected_row['id'], 'reason': 'Exercise the locked write path.',
                         'evidence_refs': [ref], 'claim_status': 'uncertain'},
                        {'kind': 'new', 'section': 'relationship',
                         'text': '新的关系认知：她想要短摘要先于长报告。',
                         'reason': 'A later preference changed the old assumption.',
                         'evidence_refs': [ref], 'claim_status': 'uncertain'},
                        {'kind': 'revision', 'section': 'relationship',
                         'text': '修改后的旧关系甲：她喜欢先看一页短摘要。', 'replace_id': revisable,
                         'reason': 'The same preference was refined.',
                         'evidence_refs': [ref], 'claim_status': 'uncertain'},
                        {'kind': 'revision', 'section': 'relationship',
                         'text': '合并后的关系丙丁：她忙时别连发消息，重要的事当面说。',
                         'replace_id': merged, 'retire_ids': [retired],
                         'reason': 'Both notes describe the same communication rule.',
                         'evidence_refs': [ref], 'claim_status': 'uncertain'},
                    ],
                    'event_moves': [], 'event_closures': [],
                }), 150, 40, 0, 'stop'

            cons = CognitiveConsolidator(cfg, store, budget, dream_model, memory=memory,
                                         profile=profile, now_fn=lambda: now[0])
            cons.update_settings({'enabled': True, 'min_new_items': 1})
            out = cons.run_once(trigger='scheduled')
            self.assertTrue(out['ok'], out)
            items = profile.read()['relationship']['items']
            current = [row for row in items if row['status'] != 'outdated']
            texts = [row['text'] for row in current]
            self.assertIn(protected, texts)
            self.assertNotIn('不应保存的改动。', texts)
            self.assertIn('新的关系认知：她想要短摘要先于长报告。', texts)
            self.assertIn('修改后的旧关系甲：她喜欢先看一页短摘要。', texts)
            self.assertIn('合并后的关系丙丁：她忙时别连发消息，重要的事当面说。', texts)
            self.assertTrue(any(row['text'] == '旧关系丙：她忙的时候不要连发消息。' and row['status'] == 'outdated'
                                for row in items))
            self.assertTrue(any(row['text'] == '旧关系丁：重要的事当面说。' and row['status'] == 'outdated'
                                for row in items))

            by_id = {row['id']: row for row in items}
            history = cons.status()['recent_runs'][0]['results']['cognition_updates']
            links = {}
            for row in history:
                self.assertNotIn('text', row)
                self.assertNotIn('replace_old_text', row)
                if row['kind'] == 'revision' and row['governance_outcome'] == 'accepted':
                    ref = row['item_id']
                    links[by_id[ref]['text']] = {
                        item['text'] for item in items if item.get('superseded_by') == ref
                    }
            self.assertEqual(links, {
                '修改后的旧关系甲：她喜欢先看一页短摘要。': {'旧关系甲：她喜欢先看短摘要。'},
                '合并后的关系丙丁：她忙时别连发消息，重要的事当面说。': {
                    '旧关系丙：她忙的时候不要连发消息。', '旧关系丁：重要的事当面说。',
                },
            })


    def test_parse_consolidation_output_ignores_legacy_experience_candidates(self):
        from veil.brain.cognitive_consolidation import parse_consolidation_output

        raw = json.dumps({
            'cognition_updates': [
                {
                    'kind': 'rewrite',
                    'section': 'facts',
                    'text': 'Lan drinks tea in the morning.',
                    'reason': 'Observed across chats.',
                    'evidence_refs': ['memory:m1'],
                    'claim_status': 'evidence_backed',
                },
            ],
            'experience_candidates': [{'kind': 'legacy', 'summary': 'should be ignored'}],
            'event_moves': [],
            'event_closures': [],
        })
        parsed = parse_consolidation_output(raw)
        self.assertEqual(len(parsed['cognition_updates']), 1)
        self.assertNotIn('experience_candidates', parsed)

    def test_select_batch_boosts_sidecar_linked_historical_anchor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = ['2026-12-01T10:00:00+08:00']
            store, cfg, budget, memory, profile = _make_env(root, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            native = NativeMemoryTools(memory, 8192, model=StubModel())
            _, st1, _ = native.invoke('hold', {
                'title': 'Alpha notebook',
                'content': 'Bought an orange stationery notebook at the corner shop.',
                'why_remembered': 'Everyday note',
                'importance': 4,
            })
            self.assertEqual(st1, '成功')
            now[0] = '2026-12-09T23:30:00+08:00'
            _, st2, _ = native.invoke('hold', {
                'title': 'Oslo rainfall',
                'content': 'Unexpected thunder shower started near Oslo harbour at midnight.',
                'why_remembered': 'Weather log',
                'importance': 4,
            })
            self.assertEqual(st2, '成功')

            db_path = root / 'data' / cfg.id / 'brain.db'
            with closing(sqlite3.connect(db_path)) as conn:
                ids = [r[0] for r in conn.execute('SELECT id FROM memories ORDER BY created ASC, id ASC')]
                self.assertEqual(len(ids), 2)
                old_id, new_id = ids[0], ids[1]
                conn.execute("UPDATE events SET status='uncertain' WHERE memory_id=?", (old_id,))
                conn.commit()
            native.sidecar.link(new_id, old_id)

            cons = CognitiveConsolidator(
                cfg, store, budget, lambda *a, **kw: ('{}', 0, 0, 0, 'stop'),
                memory=memory, profile=profile, now_fn=lambda: '2026-12-09T23:30:00+08:00',
            )
            memories = cons._read_db_memories()
            by_id = {m['id']: m for m in memories}
            self.assertIn(old_id, by_id[new_id]['links'])
            self.assertIn(new_id, by_id[old_id]['links'])

            state = cons._load_state()
            state['processed_memories'][old_id] = by_id[old_id]['fingerprint']
            batch = cons.select_batch(state, cons.settings())
            self.assertEqual([m['id'] for m in batch['new_memories']], [new_id])
            self.assertIn(old_id, [m['id'] for m in batch['anchor_memories']])


if __name__ == '__main__':
    unittest.main()
