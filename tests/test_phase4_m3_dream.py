"""Phase 4 M3 acceptance tests: Dream nightly pass, event moves/closures, cognition updates, and recovery."""
import json
import re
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
from test_native_memory import fixture_event_append
from test_phase4_m2_memory import _ScriptedModel

from tests.test_learned_context import add_note
from veil.brain import dream_batch
from veil.brain.cognitive_consolidation import (
    CognitiveConsolidator,
    parse_consolidation_output,
)
from veil.brain.storage.primitives import CLOSED_FINISHED, is_finished, is_retired
from veil.brain.learned_context import LearnedContext
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.brain.storage import brain_writer
from veil.brain.storage.brain_read import BrainRead, read_dream_memories
from veil.core.veil_agent import Budget, Character, Chat, RequestNotSent, Store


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


def _make_native(tmp_dir, *, now_ref):
    store, cfg, budget, memory, profile = _make_env(tmp_dir, now_ref=now_ref)
    return store, cfg, budget, memory, profile, NativeMemoryTools(memory, 8192, model=StubModel())


def _record_user_evidence(cons, event_id, message_id, text):
    # Synthetic input only. A real hold stores the same payload via the existing ledger route.
    cons.evidence.events().append_ledger('stage-evidence', {
        'event_id': event_id, 'kind': 'chat', 'role': 'user',
        'message_id': message_id, 'text': text,
    })


def rewrite(section, text, memory_id, reason):
    return {'kind': 'rewrite', 'section': section, 'text': text, 'reason': reason,
            'evidence_refs': ['memory:' + memory_id], 'claim_status': 'evidence_backed'}


class Phase4M3DreamTests(unittest.TestCase):
    def brain(self, now=None, *, make=_make_native):
        now = now or ['2026-12-03T23:40:00+08:00']
        fixture = make(self.enterContext(tempfile.TemporaryDirectory()), now_ref=now)
        self.addCleanup(fixture[3].__exit__, None, None, None)
        return fixture

    def dream(self, memory, profile, model=None, *, now_fn=None):
        return CognitiveConsolidator(memory.cfg, memory.store, memory.budget, model,
                                     memory=memory, profile=profile, now_fn=now_fn)

    def completed(self, dream):
        result = dream.run_once(trigger='scheduled')
        self.assertEqual(result['status'], 'completed', result)
        return result

    def hold(self, native, title, content, **fields):
        text, status, _ = native.invoke('hold', dict(title=title, content=content, **fields))
        self.assertEqual(status, '成功', text)
        return text

    def test_dream_honors_settings_changed_while_preparing_the_request(self):
        _, _, budget, memory, profile, native = self.brain(['2026-12-04T23:45:00+08:00'])
        self.hold(native, 'Monday', 'A shared fictional work session.')
        model = Mock(return_value=('{"cognition_updates":[],"event_moves":[],"event_closures":[]}', 100, 10, 0, 'stop'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        fit = dream_batch.fit_messages

        def prepare(*args, **kwargs):
            messages = fit(*args, **kwargs)
            cons.update_settings(change)
            return messages

        with patch.object(dream_batch, 'fit_messages', side_effect=prepare):
            change = {'enabled': False}
            cons.update_settings({'enabled': True})
            self.assertEqual(cons.tick()['reason'], 'stopped')
        model.assert_not_called()
        self.assertEqual(cons.status()['budget']['pending_cny'], '0')
        restarted = self.dream(memory, profile, model, now_fn=budget.clock)
        self.assertTrue(restarted.run_once()['ok'])
        model.assert_called_once()

    def test_higher_daily_cap_does_not_make_the_same_input_too_large(self):
        limits = []
        for cap in (0.016, 0.020):
            store, cfg, budget, memory, profile, _ = self.brain()
            for day in (1, 2):
                store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=f'2026-11-0{day}T10:30:00+08:00', note='A sketch.'))
            model = Mock(return_value=('{"cognition_updates":[]}', 100, 10, 0, 'stop'))
            cons = self.dream(memory, profile, model, now_fn=budget.clock)
            budget.daily = Decimal(str(cap))
            cons.update_settings({'enabled': True})
            self.assertEqual(cons.tick()['status'], 'completed')
            limits.append(model.call_args.kwargs['max_tokens'])
            hold, = [r for r in store.read('costs.jsonl') if r['type'] == 'reserve' and r['category'] == 'cognitive_consolidation']
            self.assertLessEqual(Decimal(hold['amount']), Decimal(str(cap)))
        self.assertGreaterEqual(limits[1], limits[0])

    def test_dream_uses_its_own_output_budget_and_reports_truncation(self):
        from veil.core.model_settings import ModelSettings

        store, cfg, budget, memory, profile, native = self.brain(['2026-12-04T23:45:00+08:00'])
        self.hold(native, 'Monday', 'A shared fictional work session.')
        cfg.models = ModelSettings(store.root.parent, cfg.id, {'fake': cfg.provider}, 'fake')
        cfg.models.data['output_limits'] = {'chat': 1024}
        model = Mock(return_value=('{"cognition_updates":[', 100, 2048, 0, 'length'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        result = cons.run_once()
        self.assertEqual(result['reason'], 'output_truncated', result)
        self.assertGreater(model.call_args.kwargs['max_tokens'], 2048)
        self.assertEqual(cons.status()['budget']['pending_cny'], '0')

    def test_stop_at_final_response_settles_without_applying_or_advancing(self):
        _, cfg, budget, memory, profile, native = self.brain()
        self.hold(native, 'Monday', 'A fictional drawing session.')

        def reply(messages, **kwargs):
            mid = json.loads(messages[1]['content'])['new_experiences'][0]['memory_id']
            self.assertEqual(cons.control('stop')['status'], 'stopped')
            update = rewrite('growth', 'Do not commit this.', mid, 'A lesson.')
            return json.dumps({'cognition_updates': [update]}), 100, 20, 0, 'stop'

        cons = self.dream(memory, profile, reply, now_fn=budget.clock)
        with patch.object(cons.evidence, 'apply', wraps=cons.evidence.apply) as apply:
            result = cons.run_once()
            self.assertEqual((result['status'], result['reason']), ('skipped', 'stopped'))
            apply.assert_not_called()
        self.assertEqual(budget.category_totals(cfg.id, category='cognitive_consolidation'), (Decimal('0.00036'), 0))
        self.assertFalse(cons.status()['effective']['has_pending_commit'])
        self.assertEqual(cons.status()['effective']['pending_memories'], 1)

    def test_manual_empty_after_failure_reports_result_without_calling_again(self):
        store, cfg, budget, memory, profile, native = self.brain()
        model = Mock(return_value=('not JSON', 100, 5, 0, 'stop'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        self.hold(native, 'Ferry', 'An imaginary ferry ride.')
        failed = cons.run_once()
        self.assertEqual(failed['reason'], 'invalid_response')
        self.assertTrue(native.panel_delete(failed['inputs']['new_memory_ids'][0])[0])
        self.assertEqual(cons.control('start')['status'], 'running')
        cons._manual.join(5)
        state = cons.status()['effective']
        self.assertFalse(state['running'])
        self.assertEqual(state['last_reason'], 'no_new_material')
        model.assert_called_once()

    def test_free_dream_runs_at_zero_money_cap(self):
        now = ['2026-12-04T23:45:00+08:00']
        _, cfg, budget, memory, profile, native = self.brain(now)
        self.hold(native, 'Monday', 'A shared fictional work session.')
        cfg.provider.update(input_cny_per_million=Decimal(0), output_cny_per_million=Decimal(0),
                            cached_input_cny_per_million=Decimal(0), billing='subscription')
        model = Mock(return_value=('{"cognition_updates":[],"event_moves":[],"event_closures":[]}', 1, 1, 0, 'stop'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        budget.daily = Decimal(0)
        cons.update_settings({'enabled': True})
        self.assertEqual(cons.status()['effective']['code'], 'active')
        result = cons.tick()
        self.assertTrue(result['ok'], result)
        model.assert_called_once()
        self.assertEqual(Decimal(cons.status()['budget']['spent_cny']), Decimal(0))

    def test_dream_recovery_counts_only_requests_the_ledger_confirms_were_sent(self):
        for dispatched in (False, True):
            for restart in (False, True):
                with self.subTest(dispatched=dispatched, restart=restart):
                    store, cfg, budget, memory, profile, _ = self.brain(['2026-12-04T23:45:00+08:00'])
                    cons = self.dream(memory, profile, now_fn=budget.clock)
                    request, amount = budget.reserve(cfg, category='cognitive_consolidation',
                                                     accounting='cognitive_consolidation')
                    state = cons._load_state()
                    state['in_flight'] = {'phase': 'dispatched', 'request_id': request}
                    cons._save_state(state)
                    if dispatched:
                        budget.mark_dispatched(request)
                    if restart:
                        memory.budget = Budget(store, clock=budget.clock)
                        cons = self.dream(memory, profile, now_fn=budget.clock)
                    else:
                        cons.tick()
                    self.assertEqual(cons._load_state()['runs_today'], int(dispatched))
                    self.assertEqual(cons.recent_runs()[0]['cost_cny'], float(amount) if dispatched else 0)
                    self.assertEqual(memory.budget.category_totals(cfg.id, category='cognitive_consolidation'),
                                     (amount if dispatched else 0, 0))

    def test_dream_recovers_after_multiple_billing_writes_fail(self):
        cases = ((False, False), (False, True), (True, True))
        for (sent, dispatch_written), restart in ((case, restart) for case in cases for restart in (False, True)):
            with self.subTest(sent=sent, dispatch_written=dispatch_written, restart=restart):
                store, cfg, budget, memory, profile, native = self.brain(['2026-12-04T23:45:00+08:00'])
                self.hold(native, 'Monday', 'A shared fictional work session.')
                model = Mock(return_value=('{"cognition_updates":[],"event_moves":[],"event_closures":[]}', 100, 10, 0, 'stop'))
                cons = self.dream(memory, profile, model, now_fn=budget.clock)
                append = budget._append

                def fail(kind, *args, **kwargs):
                    if kind == 'dispatch' and not sent:
                        if dispatch_written:
                            append(kind, *args, **kwargs)
                        raise OSError('dispatch failed')
                    if kind == 'settle':
                        raise OSError('settlement failed')
                    return append(kind, *args, **kwargs)

                with patch.object(budget, '_append', side_effect=fail), self.assertRaises(OSError):
                    cons.run_once(force=True)
                self.assertIsInstance(cons._load_state()['in_flight'], dict)
                pending = Decimal(cons.status()['budget']['pending_cny'])
                self.assertGreater(pending, 0)
                if restart:
                    from veil.core.veil_agent import load_chat_profile
                    clock = budget.clock
                    cfg.autonomy = {'daily_budget_cny': Decimal('2')}
                    with patch('veil.core.veil_agent.load_character', return_value=cfg):
                        _, budget = load_chat_profile(store.root, store, cfg.id)
                    budget.clock = clock
                    memory.budget = budget
                    cons = self.dream(memory, profile, model, now_fn=budget.clock)
                else:
                    cons.tick()
                self.assertIsNone(cons._load_state()['in_flight'])
                self.assertEqual(cons._load_state()['runs_today'], int(sent))
                self.assertEqual(budget.category_totals(cfg.id, category='cognitive_consolidation'),
                                 (pending if sent else 0, 0))
                self.assertEqual(model.call_count, int(sent))

    def test_unreadable_billing_leaves_interrupted_dream_pending_without_dispatch(self):
        _, _, budget, memory, profile, _ = self.brain(['2026-12-04T23:45:00+08:00'])
        cons = self.dream(memory, profile)
        interrupted = {'request_id': 'fictional-pending', 'phase': 'dispatched'}
        state = cons._load_state()
        state['in_flight'] = interrupted
        cons._save_state(state)
        model = Mock()
        with patch.object(budget, 'reconcile_unsettled', side_effect=OSError('unavailable')):
            restarted = self.dream(memory, profile, model)
            self.assertEqual(restarted.run_once(force=True)['reason'], 'billing_recovery_unavailable')
        self.assertEqual(restarted._load_state()['in_flight'], interrupted)
        model.assert_not_called()

    def test_scheduled_dream_reports_unreadable_autonomy_without_model_dispatch(self):
        now = ['2026-12-04T23:45:00+08:00']
        _, _, budget, memory, profile, native = self.brain(now)
        self.hold(native, 'Monday', 'A shared fictional work session.')
        model = Mock()
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        self.assertEqual(cons.tick()['reason'], 'disabled')
        self.assertIsNone(cons.tick(stopped=lambda: True))
        self.assertEqual(cons.status()['recent_runs'], [])
        cons.update_settings({'enabled': True})
        autonomy = memory.store.root / memory.cfg.id / 'autonomy.jsonl'
        autonomy.write_text('PRIVATE BROKEN RECORD', encoding='utf-8')
        stopped = False
        read_autonomy = cons.evidence.activities

        def stop_during_read():
            nonlocal stopped
            stopped = True
            return read_autonomy()

        with patch.object(cons.evidence, 'activities', side_effect=stop_during_read):
            result = cons.tick(stopped=lambda: stopped)
        self.assertEqual((result['status'], result['reason']), ('skipped', 'stopped'))
        self.assertEqual(cons.status()['recent_runs'], [])
        self.assertEqual(cons.status()['effective']['consecutive_failures'], 0)

        result = cons.tick()
        self.assertEqual((result['status'], result['reason']), ('failed', 'inputs_unavailable:UserError'))
        status = cons.status()
        self.assertEqual(status['effective']['last_status'], 'failed')
        self.assertEqual(status['recent_runs'][0]['reason'], result['reason'])
        self.assertNotIn('PRIVATE BROKEN RECORD', json.dumps(status))
        model.assert_not_called()
        self.assertEqual(cons.tick()['reason'], 'failure_backoff')
        autonomy.write_text('', encoding='utf-8')
        now[0] = '2026-12-05T00:15:00+08:00'
        model.return_value = ('{"cognition_updates":[],"event_moves":[],"event_closures":[]}', 1, 1, 0, 'stop')
        self.assertTrue(cons.tick()['ok'])
        self.assertEqual(cons.status()['effective']['consecutive_failures'], 0)

    def test_dream_accepts_observed_json_mode_marker_only(self):
        response = {'type': 'json_object', 'cognition_updates': [], 'event_moves': [], 'event_closures': []}
        self.assertEqual(parse_consolidation_output(json.dumps(response))['cognition_updates'], [])
        for unexpected in ({'type': 'other'}, {'unknown': True}):
            with self.assertRaisesRegex(ValueError, 'unexpected_or_missing_top_keys'):
                parse_consolidation_output(json.dumps({**response, **unexpected}))

    def test_month_old_interest_reaches_wake_dream_and_both_next_contexts(self):
        from test_thoughts import Clock

        from tests.chat_fixture import _model_script, _text_message, _tool_message
        from veil.core.facts import CacheUsage

        store, cfg, budget, memory, profile, native = self.brain()
        cfg.tools.update(enabled=True, max_steps=8, max_result_bytes=4096)
        cfg.autonomy = {'daily_max_runs': 12, 'daily_budget_cny': Decimal('3')}
        clock, idea = Clock(), 'Collect the stamps nobody keeps.'
        model, requests = _model_script(_tool_message(('one', 'thought', dict(action='create', text=idea, keep=True))),
                                        _text_message('Hello.<heart>Curious.</heart>'),
                                        _text_message('Morning.<heart>Sleepy.</heart>'))
        chat = Chat(cfg, store, budget, model, memory=memory, output=lambda _: None)
        chat.thoughts.clock = clock
        chat.send('An old railway ticket.')
        chat.send('New day.')
        self.assertIn('thought', {tool['function']['name'] for tool in requests[0][1]})
        self.assertEqual(chat.thoughts._read()[0]['text'], idea)
        clock.advance(days=31)
        cfg.provider = dict(cfg.provider, model='another-fixture')
        wake = _ScriptedModel()
        restarted = Chat(cfg, store, budget, wake, memory=memory, output=lambda _: None)
        restarted.thoughts.clock = clock
        restarted.send('Wake up', autonomy=True)
        self.assertIn(idea, str(wake.calls[0]))
        self.assertEqual(restarted.thoughts._read()[0]['touches'], 1)
        store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=budget.clock(), note='I found a violet stamp.'))
        self.hold(native, 'Stamp', 'A violet stamp from the railway.')
        lesson = 'I collect stamps for the journeys I can imagine.'
        original = None

        def reflect(messages, **kw):
            nonlocal original
            self.assertGreater(kw['max_tokens'], 2048)
            self.assertNotIn('thinking', kw)
            self.assertNotIn('request_timeout', kw)
            i = sum(m['role'] == 'tool' for m in messages)
            payload = json.loads(messages[1]['content'])
            mid = payload['new_experiences'][0]['memory_id']
            activity = payload['autonomous_experiences'][0]['ref']
            if i == 2:
                original = re.search(r'\[chat:([\w-]+)\] An old railway ticket', messages[-1]['content'])[1]
            calls = [('my_log', dict(query='violet')), ('dig_back', dict(keywords='railway ticket')),
                     ('dig_back', dict(message_id=original)), ('read_memory', dict(memory_id=mid))]
            if i < len(calls):
                name, args = calls[i]
                self.assertIn(name, {s['function']['name'] for s in kw['tools']})
                reply = _tool_message((str(i), name, args))
                reply.reasoning_content = 'fixture'
                return reply, 100, 3200, CacheUsage(0, 'reported', None, 3100), 'tool_calls'
            results = [r['content'] for r in messages if r['role'] == 'tool']
            for part, text in zip(('violet stamp', 'railway ticket', 'railway ticket', 'violet stamp'), results, strict=True):
                self.assertIn(part, text)
            update = rewrite('growth', lesson, mid, 'A new stamp brought back the railway.')
            update['evidence_refs'] = ['chat:' + original, activity]
            return json.dumps({'cognition_updates': [update]}), 150, 50, 0, 'stop'

        result = self.dream(memory, profile, reflect).run_once()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['completion_tokens'], 12850)
        self.assertEqual(result['results']['cognition_updates'][0]['governance_outcome'], 'accepted')
        for auto in (False, True):
            model = _ScriptedModel()
            Chat(cfg, store, budget, model, memory=memory).send('Hello', autonomy=auto)
            self.assertIn(lesson, str(model.calls[0]))

    def test_backlog_shrinks_across_restarts_with_fresh_daily_material(self):
        now = ['2026-12-01T23:40:00+08:00']
        store, cfg, budget, memory, profile = self.brain(now, make=_make_env)
        def seed(db):
            for i in range(171):
                brain_writer.apply_create_memory(db, dict(id=f'm{i}', title=f'Album {i}', body='A different stamp. ' * 25,
                                                         created=f'2026-11-{1+i%28:02}T10:00:00+08:00'))
        memory.brain_authority.write_event_rows(seed)
        for i in range(554):
            store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=f'2026-11-01T{i//60:02}:{i%60:02}:00+08:00', note=f'Sketch {i}'))
        model = Mock(return_value=('{"cognition_updates":[]}', 120, 20, 0, 'stop'))
        dream = self.dream(memory, profile, model, now_fn=budget.clock)
        dream.update_settings({'enabled': True})
        self.assertEqual(dream.status()['effective']['pending_memories'], 171)
        for day in range(1, 4):
            now[0] = f'2026-12-{day:02}T23:40:00+08:00'
            store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=now[0], note='Today'))
            remaining = 725 if day == 1 else 0
            while True:
                dream = self.dream(memory, profile, model, now_fn=budget.clock)
                result = self.completed(dream)
                if remaining in (725, 0):
                    self.assertIn('autonomy:' + now[0], result['inputs']['autonomy_ids'])
                status = dream.status()['effective']
                count = status['pending_memories'] + status['pending_autonomy']
                if not count:
                    break
                self.assertLess(count, remaining)
                remaining = count
        self.assertEqual(dream.run_once()['reason'], 'no_new_material')

    def test_dream_learns_a_routine_from_separate_experiences(self):
        store, cfg, budget, memory, profile, native = self.brain(['2026-12-04T23:45:00+08:00'])
        for title, detail in [('Monday', 'At 2am she started packing orders.'),
                              ('Friday', 'At 3am she drew a poster for the Oslo conference.')]:
            self.hold(native, title, detail, why_remembered='Shared work session')

        note = 'She often works late at night.'
        previous = 'I have become more patient.'
        self.assertEqual(add_note(profile, 'growth', previous)[1], '成功')
        cited = set()

        def dream(messages, **kwargs):
            experiences = json.loads(messages[-1]['content'])['new_experiences']
            self.assertEqual({m['title'] for m in experiences}, {'Monday', 'Friday'})
            cited.update(m['ref'] for m in experiences)
            incomplete = {'memory_ref': experiences[0]['ref'], 'reason': 'No replacement story.'}
            malformed = dict(kind='rewrite', section='growth', text={'growth': ['invalid']},
                             reason='A late night.', evidence_refs=[experiences[0]['ref']])
            return json.dumps({'event_revisions': [incomplete], 'cognition_updates': [malformed, {
                'kind': 'rewrite', 'section': 'facts', 'text': note,
                'reason': 'Two separate late work sessions.',
                'evidence_refs': [m['ref'] for m in experiences],
                'claim_status': 'evidence_backed',
            }]}), 150, 40, 0, 'stop'

        cons = self.dream(memory, profile, dream, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        result = self.completed(cons)
        self.assertEqual(result['results']['event_revisions'][0]['outcome'], 'needs_full_revision')
        self.assertIn(previous, profile.status()['sections']['growth']['text'])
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

    def test_dream_does_not_send_an_anchor_edited_while_ranking(self):
        _, _, budget, memory, profile, native = self.brain()
        for title in ('Anchor', 'Rain in the mountains'):
            native.events.record(title, title, at='2026-11-01T10:00:00+08:00' if title == 'Anchor' else '2026-12-02T10:00:00+08:00')
        cons = self.dream(memory, profile, now_fn=budget.clock)
        old = cons.evidence.memories()[0]
        def rank(db, chosen, pool, *args):
            with closing(sqlite3.connect(db, timeout=0.1)) as conn, conn:
                conn.execute("UPDATE memories SET title='Changed since selection' WHERE id=?", (old['id'],))
            return [m for m in pool if m['id'] == old['id']]
        with patch('veil.brain.cognitive_consolidation.dream_anchors', side_effect=rank), \
             patch.object(cons.evidence, 'memories', wraps=cons.evidence.memories) as reads:
            batch = cons.select_batch({'processed_memories': {old['id']: old['fingerprint']}}, cons.settings())
        self.assertEqual([call.args for call in reads.call_args_list], [(), ([old['id']],)])
        self.assertEqual(batch['anchor_memories'], [])
        sent = dream_batch.fit_messages('dream', batch, 20000, as_of=cons._now(), calibration=0.4)[-1]
        self.assertNotIn('memory:' + old['id'], sent['batch_refs'])

    def test_quiet_open_event_is_a_bounded_anchor_and_silence_cannot_close_it(self):
        store, cfg, budget, memory, profile, native = self.brain()
        for title in ('Old garden plan', 'New weather note'):
            native.events.record(title, title, at='2026-11-01T10:00:00+08:00' if title.startswith('Old') else '2026-12-02T10:00:00+08:00')
        old_eid = next(iter(native.events.events()))
        cons = self.dream(memory, profile, now_fn=budget.clock)
        values = cons.settings()
        _record_user_evidence(cons, old_eid, 'garden-progress', 'The garden plan remains in progress.')
        memories = cons.evidence.memories()
        old = next(m for m in memories if m['event_id'] == old_eid)
        from veil.brain.dream_batch import dream_anchors
        def rank_without_reader(db, *args):
            with closing(sqlite3.connect(db, timeout=0.1)) as connection:
                connection.execute('BEGIN EXCLUSIVE')
                connection.rollback()
            return dream_anchors(db, *args)

        with patch('veil.brain.cognitive_consolidation.dream_anchors', side_effect=rank_without_reader):
            batch = cons.select_batch({'processed_memories': {old['id']: old['fingerprint']},
                                       'totals': {'completed': 0}}, values)
        self.assertIn(old['id'], [m['id'] for m in batch['anchor_memories']])
        single = dict(batch, anchor_memories=batch['anchor_memories'][:1], autonomy_items=[])
        sent = dream_batch.fit_messages('dream', single, 20000, as_of=cons._now(), calibration=0.4)[-1]
        summary, _ = cons.evidence.apply({'cognition_updates': [], 'event_closures': [
            {'event_ref': 'event:' + old_eid, 'reason': 'Old checkpoint'},
            {'event_ref': 'event:' + old_eid, 'reason': 'It is old',
             'evidence_ref': 'chat:not-a-source-of-this-event',
             'evidence_quote': 'The garden plan remains in progress.'},
            {'event_ref': 'event:' + old_eid, 'reason': 'Fabricated completion',
             'evidence_ref': 'chat:garden-progress',
             'evidence_quote': 'The garden plan is completely resolved.'},
        ]}, sent, totals=cons._load_state()['totals'])
        self.assertEqual(summary['rejected_ungrounded'], 3)
        self.assertEqual(native.events.events()[old['event_id']]['status'], 'open')

    def test_legacy_version_is_upgraded_once_then_only_edits_are_processed(self):
        store, cfg, budget, memory, profile, native = self.brain()
        native.events.record('An old garden plan.', 'Garden')
        dream = self.dream(memory, profile, Mock(return_value=('{"cognition_updates":[]}', 12, 5, 0, 'stop')))
        card, = dream.evidence.memories()
        state = dream._load_state()
        state['processed_memories'][card['id']] = card['fingerprint']
        dream._save_state(state)
        self.assertEqual(dream.run_once()['reason'], 'no_new_material')
        self.assertNotEqual(dream._load_state()['processed_memories'][card['id']], card['fingerprint'])
        native.panel_lock(card['id'], True)
        self.assertTrue(dream.run_once()['ok'])
        self.assertEqual(dream.run_once()['reason'], 'no_new_material')
        dream.model.assert_called_once()

    def test_one_quiet_anchor_rotates_through_even_sized_pool(self):
        now = ['2026-12-03T23:40:00+08:00']
        store, cfg, budget, memory, profile = self.brain(now, make=_make_env)
        cons = self.dream(memory, profile)
        memories = [
            {'id': key, 'fingerprint': f'fp-{key}', 'title': title, 'body': title, 'importance': 5,
             'pinned': False, 'event_id': f'event-{key}', 'event_status': 'open', 'chat_refs': [],
             'event_story': '', 'stage_count': 1, 'meaning': '', 'why_remembered': '',
             'created': now[0], 'last_active': now[0], 'deliveries': 0}
            for key, title in [('a', 'Garden path'), ('b', 'Coat repair'), ('c', 'A new telescope')]
        ]
        known = {m['id']: m['fingerprint'] for m in memories[:2]}
        with patch.object(cons.evidence, 'memories', side_effect=lambda ids=None: (
                [dict(m) for m in memories if m['id'] in ids] if ids is not None else [dict(m) for m in memories])):
            batches = [cons.select_batch({'processed_memories': known, 'totals': {'completed': i}},
                                         {**cons.settings(), 'max_anchor_memories': 1}) for i in (0, 1)]
        self.assertEqual({b['anchor_memories'][0]['id'] for b in batches}, set(known))
        self.assertNotEqual(batches[0]['batch_key'], batches[1]['batch_key'])

    def test_payload_trimming_keeps_an_anchor_before_extra_new_items(self):
        store, cfg, budget, memory, profile = self.brain(make=_make_env)
        cons = self.dream(memory, profile)
        sample = {'id': 'old', 'fingerprint': 'old-fp', 'title': 'A past conversation',
                  'body': 'We talked about the garden and agreed on a plan.',
                  'created': '2026-11-01T10:00:00+08:00', 'importance': 5,
                  'pinned': False, 'deliveries': 0, 'distinct_days': 0,
                  'why_remembered': 'Shared plan', 'meaning': '', 'event_id': 'event-old',
                  'stage_count': 1, 'event_story': '', 'chat_refs': []}
        batch = {'new_memories': [{**sample, 'id': f'new{i}', 'event_id': f'event-new{i}'}
                                  for i in range(4)],
                 'anchor_memories': [sample], 'autonomy_items': [],
                 'existing_cognition': cons.evidence.snapshot()}
        old_text = 'A long relationship item. ' * 12
        batch['existing_cognition']['relationship_items'] = [
            {'id': 'relationship-item', 'text': old_text, 'status': 'confirmed', 'source': 'character',
             'locked': False},
        ]
        from veil.core.facts import estimate_request_tokens
        payload = dream_batch.build_payload(dict(batch, new_memories=batch['new_memories'][:2]), as_of=cons._now())
        self.assertEqual(payload['existing_cognition']['relationship'][0]['text'], old_text)
        limit = estimate_request_tokens([{'role': 'system', 'content': 'dream'},
                                         {'role': 'user', 'content': json.dumps(
                                             payload, ensure_ascii=False, allow_nan=False)}], calibration=0.4)
        with patch.object(dream_batch, 'estimate_request_tokens', wraps=estimate_request_tokens) as estimates:
            messages, tokens, size, error, sent = dream_batch.fit_messages(
                'dream', batch, limit, as_of=cons._now(), calibration=0.4)
        requests = [call.args[0][-1]['content'] for call in estimates.call_args_list]
        self.assertEqual(len(requests), len(set(requests)))
        self.assertLessEqual(tokens, limit)
        self.assertGreater(size, limit, 'a byte count must not act as a token ceiling')
        self.assertEqual(error, '')
        self.assertEqual(len(sent['anchor_memories']), 1)
        self.assertEqual(len(sent['new_memories']), 2)
        wire = json.loads(messages[-1]['content'])
        shown = wire['new_experiences'] + wire['related_past_anchors']
        self.assertEqual(set(sent['batch_refs']), {ref for m in shown for ref in (m['ref'], m['event_ref'])})
        self.assertEqual(sent['inputs_summary']['trimmed_new_count'], 2)
        self.assertNotIn('whole', batch['new_memories'][0])
        self.assertEqual(json.loads(json.dumps(sent)), sent)  # No second checkpoint representation.


    def test_missed_night_is_context_for_the_next_dream_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = datetime.now(timezone(timedelta(hours=8))).date()
            today = previous + timedelta(days=1)
            now = [f'{previous}T21:00:00+08:00']
            store, cfg, budget, memory, profile, native = _make_native(tmp, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            self.hold(native, 'The fictional lake lamp',
                'We noticed a small light at the lake and wrote down the date.',
                why_remembered='A quiet moment')
            calls = []
            def dream(messages, **kwargs):
                calls.append(json.loads(messages[-1]['content']))
                return '{"cognition_updates":[]}', 120, 20, 0, 'stop'
            cons = self.dream(memory, profile, dream, now_fn=lambda: now[0])
            cons.update_settings({'enabled': True})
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
            (Path(tmp) / cons.log_file).unlink(missing_ok=True)
            result = cons.run_once(trigger='scheduled')
            self.assertEqual(result['status'], 'completed', result)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]['previous_night']['date'], previous.isoformat())
            self.assertIn('memory budget was unavailable', calls[0]['previous_night']['summary'])

    def test_rewrite_conflict_keeps_material_for_next_scheduled_dream(self):
        day = datetime.now(timezone(timedelta(hours=8))).date()
        now = [f'{day}T23:40:00+08:00']
        store, cfg, budget, memory, profile, native = self.brain(now)
        self.hold(native, 'The paper lighthouse', 'Lan asked me to listen before helping to repair the lamp.',
            why_remembered='I was too quick to start fixing it.')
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

        cons = self.dream(memory, profile, dream, now_fn=lambda: now[0])
        cons.update_settings({'enabled': True})

        first = cons.run_once(trigger='scheduled')
        self.assertIn('Section changed since the request',
                      first['results']['cognition_updates'][0]['message'])
        self.assertEqual(profile.status()['sections']['growth']['text'], edited)
        self.assertEqual(len(calls), 1)
        second = cons.run_once(trigger='scheduled')
        self.assertEqual(second['status'], 'completed', second)
        self.assertEqual(second['results']['cognition_updates'][0]['governance_outcome'], 'accepted')
        self.assertEqual(len(calls), 2)
        self.assertIn(evidence, [item['event_ref'] for item in calls[1]['new_experiences']])
        self.assertEqual(profile.status()['sections']['growth']['text'], edited + '\n\n' + insight)

    def test_dream_does_not_silently_drop_later_event_actions(self):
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
        for action in ('forward', 'recall', 'reverse', 'reverse_legacy'):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                now = ['2026-12-13T23:40:00+08:00']
                store, cfg, budget, memory, profile, native = _make_native(tmp, now_ref=now)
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
                    self.assertEqual(target['title'], 'Zurich copper key celestial stamp')
                    self.assertLess(target['event_first_at'], item['event_first_at'])
                    self.assertGreaterEqual(len(data['related_past_anchors']), 4)
                    self.assertTrue({a['title'] for a in fallback[:2]} <=
                                    {a['title'] for a in data['related_past_anchors']})
                    self.assertIn('Oslo poster 5', [a['title'] for a in data['related_past_anchors']])
                    self.assertIn(item['source_chat']['ref'], item['user_chat_refs'])
                    return json.dumps({'cognition_updates': [{
                        'kind': 'rewrite', 'section': 'growth',
                        'text': 'I should check where a key went before assuming it is gone.',
                        'evidence_refs': [item['source_chat']['ref']], 'reason': 'Avery gave the actual location.',
                    }], 'event_moves': [
                        {'memory_ref': target['ref'] if action.startswith('reverse') else item['ref'],
                         'to_event_ref': item['event_ref'] if action.startswith('reverse') else target['event_ref'],
                         'story': 'I was wrong about the copper key. She kept it safe in her blue envelope.',
                         'reason': 'She corrected the earlier whereabouts of that same key.'}
                    ]}), 120, 20, 0, 'stop'

                try:
                    old_time = '2026-11-21T20:00:00' + ('' if action == 'reverse_legacy' else '+08:00')
                    old = events.record('The Zurich observatory copper key had vanished.',
                                        'Zurich copper key celestial stamp', at=old_time,
                                        interpretation='I assumed that the key was gone.')['event_id']
                    for i in range(6):
                        linked = events.record(f'Oslo workshop safety poster missing lantern {i}.',
                                               f'Oslo poster {i}', at=f'2026-11-{22+i:02}T20:00:00+08:00',
                                               importance=9)['event_id']
                    cons = self.dream(memory, profile, model, now_fn=lambda: now[0])
                    cons.update_settings({'enabled': True})
                    state = cons._load_state()
                    state['processed_memories'] = {m['id']: m['fingerprint'] for m in cons.evidence.memories()}
                    state['totals']['completed'] = 2
                    cons._save_state(state)
                    when = '2026-12-13T21:10:00+08:00'
                    row = {'role': 'user', 'message_id': 'z-key-source', 'content': source, 'time': when}
                    store.append(f'{cfg.id}/chat.jsonl', row)
                    short = [f'a-ack-{i}' for i in range(7)]
                    for mid in short:
                        store.append(f'{cfg.id}/chat.jsonl', {**row, 'message_id': mid, 'content': '嗯。'})
                    saved = events.record('In Oslo we talked about a correction to a missing copper key.',
                                          'Oslo key correction', at=when, why='I finally learned where it was.',
                                          interpretation='I was relieved and embarrassed.',
                                          source={'kind': 'chat', 'message_ids': ['z-key-source', *short]})
                    self.assertNotEqual(saved['event_id'], old)
                    native.sidecar.link(events.events()[saved['event_id']]['memory_id'],
                                        events.events()[linked]['memory_id'])
                    with patch.object(cons.evidence, 'source_chats', return_value={}):
                        fallback = cons.select_batch(cons._load_state(), cons.settings())['anchor_memories']
                    if action == 'recall':
                        (store.root / cfg.id / 'chat.jsonl').write_text(
                            json.dumps({**row, 'recalled': True}) + '\n', encoding='utf-8')
                    out = self.completed(cons)
                    self.assertEqual(len(calls), 1)
                    if action == 'recall':
                        self.assertNotIn('source_chat', calls[0]['new_experiences'][0])
                        self.assertTrue(calls[0]['related_past_anchors'])
                        self.assertEqual(len(events.stages(old)), 1)
                    elif action.startswith('reverse'):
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
                        now[0] = '2026-12-14T23:40:00+08:00'
                        restarted = self.dream(memory, profile, model, now_fn=budget.clock)
                        self.assertEqual(restarted.tick()['reason'], 'no_new_material')
                        self.assertEqual(len(calls), 1)
                finally:
                    memory.__exit__(None, None, None)

    def test_midnight_truncation_shrinks_after_restart_and_does_not_strand_a_single_tail(self):
        now = ['2026-12-03T23:59:55+08:00']
        store, cfg, budget, memory, profile, native = self.brain(now)
        for title in ('Paper', 'Ink'):
            self.hold(native, title, title + ' for the Oslo drawing.')
        batches = []

        def model(messages, **kwargs):
            batches.append([m['ref'] for m in json.loads(messages[-1]['content'])['new_experiences']])
            if len(batches) == 1:
                now[0] = '2026-12-04T00:00:05+08:00'
                return '{', 120, kwargs['max_tokens'], 0, 'length'
            return '{"cognition_updates":[]}', 120, 20, 0, 'stop'

        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        self.assertEqual(cons.tick()['reason'], 'output_truncated')
        self.assertEqual(cons.status()['effective']['runs_today'], 0)
        reserved, = [r for r in store.read('costs.jsonl') if r['type'] == 'reserve' and r['category'] == 'cognitive_consolidation']
        self.assertEqual(reserved['period'][:10], cons._load_state()['day'])
        now[0] = '2026-12-04T00:20:00+08:00'
        restarted = self.dream(memory, profile, model, now_fn=budget.clock)
        self.assertEqual(restarted.tick()['status'], 'completed')
        self.assertTrue(restarted._load_state()['batch_retry']['continuation'])
        self.assertEqual(restarted.tick()['status'], 'completed')
        self.assertEqual(list(map(len, batches)), [2, 1, 1])
        self.assertCountEqual(batches[0], batches[1] + batches[2])
        self.assertFalse(restarted._load_state()['batch_retry'])

    def test_empty_backlog_accepts_one_fresh_activity(self):
        for stop in ('stop', 'length'):
            with self.subTest(stop=stop):
                now = ['2026-12-01T23:40:00+08:00']
                store, cfg, budget, memory, profile, native = self.brain(now)
                for title in ('Oslo train', 'Quantum lecture', 'Art conference'):
                    self.hold(native, title, title + ' yesterday.')
                model = Mock(return_value=('{"cognition_updates":[]}', 120, 20, 0, stop))
                cons = self.dream(memory, profile, model, now_fn=budget.clock)
                cons.update_settings({'enabled': True})
                first = cons.tick()
                self.assertEqual(first['status'], 'completed' if stop == 'stop' else 'failed')
                waiting = {e['memory_id'] for e in native.events.events().values()}
                if stop == 'stop':
                    waiting.difference_update(first['inputs']['new_memory_ids'])
                self.assertEqual(len(waiting), 0 if stop == 'stop' else 3)
                for mid in waiting:
                    self.assertTrue(native.panel_delete(mid)[0])

                now[0] = '2026-12-02T23:40:00+08:00'
                self.assertEqual(self.dream(memory, profile, model, now_fn=budget.clock).tick()['reason'], 'no_new_material')
                now[0] = '2026-12-03T23:40:00+08:00'
                store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=now[0], result='完成', note='A new painting.'))
                self.assertEqual(self.dream(memory, profile, model, now_fn=budget.clock).tick()['reason'], 'output_truncated' if stop == 'length' else '')
                self.assertEqual(model.call_count, 2)

    def test_a_successful_small_batch_releases_space_for_activity_and_new_arrivals(self):
        now = ['2026-12-03T23:41:00+08:00']
        store, cfg, budget, memory, profile, native = self.brain(now)
        self.hold(native, 'Bus', 'A bus to Oslo.')
        store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=now[0], result='完成', note='I drew a crane.'))
        model = Mock(side_effect=[('{', 50, 2048, 0, 'length'), ('{"cognition_updates":[]}', 50, 5, 0, 'stop'),
                                  ('{"cognition_updates":[]}', 50, 5, 0, 'stop')])
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        self.assertEqual(cons.tick()['reason'], 'output_truncated')
        now[0] = '2026-12-04T00:20:00+08:00'
        self.assertEqual(cons.tick()['status'], 'completed')
        self.hold(native, 'Plane', 'A flight to Oslo.')
        now[0] = '2026-12-04T23:41:00+08:00'
        restarted = self.dream(memory, profile, model, now_fn=budget.clock)
        self.assertEqual(restarted.tick()['status'], 'completed')
        self.assertIn('I drew a crane.', str(model.call_args))
        self.assertEqual(restarted.select_batch(restarted._load_state(), restarted.settings())['new_count'], 0)

    def test_individual_cutoffs_do_not_alternate_forever_or_reset_on_unrelated_success(self):
        now = ['2026-12-01T23:40:00+08:00']
        store, cfg, budget, memory, profile, _ = self.brain(now)
        model = Mock(return_value=('{', 120, 2048, 0, 'length'))
        for day in (1, 2):
            store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=f'2026-11-0{day}T10:00:00+08:00',
                         result='完成', note=f'Sketch {day}'))
        self.dream(memory, profile, model, now_fn=budget.clock).update_settings({'enabled': True})
        for day in range(1, 7):
            now[0] = f'2026-12-0{day}T23:40:00+08:00'
            self.dream(memory, profile, model, now_fn=budget.clock).tick()
        self.assertEqual(model.call_count, 3)
        model.return_value = ('{"cognition_updates":[]}', 20, 5, 0, 'stop')
        store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=now[0], result='完成', note='A new painting.'))
        self.assertEqual(self.dream(memory, profile, model, now_fn=budget.clock).tick()['status'], 'completed')
        now[0] = '2026-12-07T23:40:00+08:00'
        self.assertEqual(self.dream(memory, profile, model, now_fn=budget.clock).tick()['status'], 'skipped')
        self.assertEqual(model.call_count, 4)

    def test_manual_retry_reaches_the_next_paused_item_after_restart(self):
        from types import SimpleNamespace

        from veil.brain.brain_p4_api import run_consolidation

        now = ['2026-12-01T23:40:00+08:00']
        store, cfg, budget, memory, profile, _ = self.brain(now)
        for day in (1, 2):
            store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=f'2026-11-0{day}T10:00:00+08:00',
                         result='完成', note=f'Sketch {day}'))
        model = Mock(return_value=('{', 120, 2048, 0, 'length'))

        def restart(day):
            now[0] = f'2026-12-0{day}T23:40:00+08:00'
            return self.dream(memory, profile, model, now_fn=budget.clock)

        restart(1).update_settings({'enabled': True})
        for day in (1, 2, 3):
            self.assertEqual(restart(day).tick()['reason'], 'output_truncated')
        hub = SimpleNamespace(chat=SimpleNamespace(consolidation=restart(4)))
        self.assertEqual(run_consolidation(hub)['reason'], 'output_truncated')
        first, = json.loads(model.call_args.args[0][-1]['content'])['autonomous_experiences']
        hub.chat.consolidation = restart(5)
        model.return_value = ('{"cognition_updates":[]}', 20, 5, 0, 'stop')
        result = run_consolidation(hub)
        second, = json.loads(model.call_args.args[0][-1]['content'])['autonomous_experiences']
        self.assertCountEqual((first['decision'], second['decision']), ('Sketch 1', 'Sketch 2'))
        self.assertIn('1 条材料已暂停', result['consolidation']['effective']['status_text'])
        self.assertEqual(restart(6).tick()['reason'], 'output_truncated_single')
        self.assertEqual(model.call_count, 5)

    def test_single_cutoff_does_not_loop_and_the_ui_can_retry_after_backoff(self):
        from types import SimpleNamespace

        from veil.brain.brain_p4_api import run_consolidation

        now = ['2026-12-03T23:41:00+08:00']
        _, _, budget, memory, profile, native = self.brain(now)
        self.hold(native, 'Bird', 'A bird flew by.')
        model = Mock(side_effect=[('{', 10, 2048, 0, 'length'), ('{"cognition_updates":[]}', 20, 5, 0, 'stop')])
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        self.assertEqual(cons.tick()['reason'], 'output_truncated')
        now[0] = '2026-12-04T00:21:00+08:00'
        restarted = self.dream(memory, profile, model, now_fn=budget.clock)
        self.assertEqual(restarted.tick()['reason'], 'output_truncated_single')
        self.assertEqual(model.call_count, 1)
        hub = SimpleNamespace(chat=SimpleNamespace(consolidation=restarted))
        self.assertIn('1 条材料已暂停', restarted.status()['effective']['status_text'])
        result = run_consolidation(hub, force=False)
        self.assertEqual(result['status'], 'completed')
        self.assertNotIn('材料已暂停', result['consolidation']['effective']['status_text'])

    def test_manual_retry_prioritizes_paused_activity_over_new_memory(self):
        from types import SimpleNamespace

        from veil.brain.brain_p4_api import run_consolidation

        now = ['2026-12-01T23:30:00+08:00']
        store, cfg, budget, memory, profile, native = self.brain(now)
        for minute in (10, 11):
            store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=f'2026-12-01T23:{minute}:00+08:00', note='Sketch.'))
        model = Mock(return_value=('{', 50, 2048, 0, 'length'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        self.assertEqual(cons.tick()['reason'], 'output_truncated')
        now[0] = '2026-12-01T23:50:00+08:00'
        self.assertEqual(cons.tick()['reason'], 'output_truncated')
        paused = json.loads(model.call_args.args[0][-1]['content'])['autonomous_experiences']
        self.assertEqual(len(paused), 1)
        now[0] = '2026-12-02T12:00:00+08:00'
        self.hold(native, 'Station', 'I sketched the station.')
        mid = next(iter(native.events.events().values()))['memory_id']
        model.return_value = ('{"cognition_updates":[]}', 50, 5, 0, 'stop')
        hub = SimpleNamespace(chat=SimpleNamespace(consolidation=self.dream(memory, profile, model, now_fn=budget.clock)))
        result = run_consolidation(hub, force=False)
        self.assertEqual(result['status'], 'completed')
        sent = json.loads(model.call_args.args[0][-1]['content'])
        self.assertEqual(sent['autonomous_experiences'], paused)
        self.assertFalse(sent['new_experiences'])
        self.assertNotIn('材料已暂停', result['consolidation']['effective']['status_text'])
        self.assertTrue(native.panel_delete(mid)[0])
        now[0] = '2026-12-03T23:40:00+08:00'
        self.assertEqual(self.dream(memory, profile, model, now_fn=budget.clock).tick()['status'], 'completed')
        tail = json.loads(model.call_args.args[0][-1]['content'])['autonomous_experiences']
        self.assertEqual(len(tail), 1)
        self.assertNotEqual(tail, paused)

    def test_blocked_memory_is_not_reintroduced_as_an_anchor(self):
        now = ['2026-12-01T23:41:00+08:00']
        store, cfg, budget, memory, profile, native = self.brain(now)
        self.hold(native, 'Station', 'I drew the station on paper.')
        model = Mock(return_value=('{', 50, 2048, 0, 'length'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        self.assertEqual(cons.tick()['reason'], 'output_truncated')
        model.return_value = ('{"cognition_updates":[]}', 50, 5, 0, 'stop')
        for day in (2, 3):
            now[0] = f'2026-12-0{day}T23:41:00+08:00'
            store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=now[0], note='More station sketches.'))
            self.assertEqual(self.dream(memory, profile, model, now_fn=budget.clock).tick()['status'], 'completed')
            sent = json.loads(model.call_args.args[0][-1]['content'])
            self.assertFalse(sent['new_experiences'] or sent['related_past_anchors'])
            self.assertIn('1 条材料已暂停', cons.status()['effective']['status_text'])
        original = json.loads(model.call_args_list[0].args[0][-1]['content'])['new_experiences'][0]
        self.assertTrue(native.panel_edit(original['memory_id'], {'content': 'A new sketch arrived.'})[0])
        self.assertNotIn('被截断', cons.status()['effective']['status_text'])
        self.assertTrue(native.panel_delete(original['memory_id'])[0])
        now[0] = '2026-12-04T23:41:00+08:00'
        restarted = self.dream(memory, profile, model, now_fn=budget.clock)
        self.assertEqual(restarted.run_once()['reason'], 'no_new_material')
        self.assertEqual(restarted.tick()['reason'], 'no_new_material')

    def test_one_new_activity_is_enough_and_edited_tool_results_reenter(self):
        store, cfg, budget, memory, profile, _ = self.brain()
        path = f'{cfg.id}/autonomy.jsonl'
        note = 'A private observation. ' * 50
        tool = dict(tool='scribble', state='成功', path='a')
        row = dict(started_at=budget.clock(), note=note, tools=[tool] * 9)
        store.append(path, row)
        model = Mock(return_value=('{"cognition_updates":[]}', 100, 10, 0, 'stop'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        self.assertTrue(cons.run_once()['ok'])
        item, = json.loads(model.call_args.args[0][-1]['content'])['autonomous_experiences']
        self.assertEqual((item['decision'], len(item['ok_tools'])), (note.strip(), 9))
        self.assertEqual(cons.run_once()['reason'], 'no_new_material')
        row['tools'][-1] = dict(tool, path='b')
        (store.root / path).write_text(json.dumps(row) + '\n', encoding='utf8')
        self.assertEqual(cons.status()['effective']['pending_autonomy'], 1)

    def test_restored_standalone_memory_is_compared_to_its_last_processed_version(self):
        now = ['2026-12-01T23:41:00+08:00']
        _, cfg, budget, memory, profile, native = self.brain(now)
        cfg.memory.pop('events')
        self.hold(native, 'Ferry', 'I watched the boats.')
        model = Mock(return_value=('{"cognition_updates":[]}', 100, 10, 0, 'stop'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        self.completed(cons)
        for day, title in ((2, 'Boat'), (3, 'Ferry')):
            item, = json.loads(model.call_args.args[0][-1]['content'])['new_experiences']
            self.assertTrue(native.panel_edit(item['memory_id'], {'title': title})[0])
            now[0] = f'2026-12-0{day}T23:41:00+08:00'
            self.completed(self.dream(memory, profile, model, now_fn=budget.clock))
            self.assertEqual(json.loads(model.call_args.args[0][-1]['content'])['new_experiences'][0]['title'], title)
        now[0] = '2026-12-04T23:41:00+08:00'
        self.assertEqual(cons.tick()['reason'], 'no_new_material')
        self.assertEqual(model.call_count, 3)

    def test_recovery_drains_the_tail_beyond_the_normal_selection_limit(self):
        now = ['2026-12-01T23:41:00+08:00']
        store, cfg, budget, memory, profile, _ = self.brain(now)
        for day in range(1, 11):
            store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=f'2026-11-{day:02d}T10:30:00+08:00', note='A sketch.'))
        model = Mock(return_value=('{', 50, 2048, 0, 'length'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        self.assertEqual(cons.tick()['reason'], 'output_truncated')
        model.return_value = ('{"cognition_updates":[]}', 50, 5, 0, 'stop')
        processed = []
        for day in (2, 3):
            now[0] = f'2026-12-0{day}T23:41:00+08:00'
            result = self.dream(memory, profile, model, now_fn=budget.clock).tick()
            processed.extend(result['inputs']['autonomy_ids'])
        self.assertEqual(len(processed), 10)
        self.assertEqual(len(set(processed)), 10)

    def test_declined_growth_does_not_rebill_the_same_material(self):
        for reason in ('rejected_budget', 'profile_unavailable'):
            with self.subTest(reason=reason):
                self.check_declined_growth(reason)

    def check_declined_growth(self, reason):
        now = ['2026-12-01T23:41:00+08:00']
        store, cfg, budget, memory, profile, _ = self.brain(now)
        if reason == 'profile_unavailable':
            profile = None
        else:
            profile.section_budgets['growth'] = 60
        for day in (1, 2):
            store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=f'2026-11-0{day}T10:30:00+08:00', note='A sketch.'))

        def model(messages, **kwargs):
            items = json.loads(messages[-1]['content'])['autonomous_experiences']
            change = dict(kind='rewrite', section='growth', text='I enjoy drawing stations. ' * 5,
                          reason='I made sketches.', evidence_refs=[it['ref'] for it in items])
            return json.dumps({'cognition_updates': [change]}), 120, 20, 0, 'stop'

        cons = self.dream(memory, profile, Mock(side_effect=model), now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        update, = cons.tick()['results']['cognition_updates']
        self.assertEqual(update['governance_outcome'], reason)
        now[0] = '2026-12-02T23:41:00+08:00'
        self.assertEqual(self.dream(memory, profile, cons.model, now_fn=budget.clock).tick()['reason'], 'no_new_material')
        self.assertEqual(cons.model.call_count, 1)

    def test_restart_after_story_write_does_not_treat_the_revision_as_new(self):
        now = ['2026-12-03T23:41:00+08:00']
        _, _, budget, memory, profile, native = self.brain(now)
        self.hold(native, 'Footsteps', 'I thought I heard a bird.')

        def model(messages, **kwargs):
            item, = json.loads(messages[-1]['content'])['new_experiences']
            revision = dict(memory_ref=item['ref'], reason='I saw the cat.', story='The cat had arrived.')
            return json.dumps({'cognition_updates': [], 'event_revisions': [revision]}), 120, 40, 0, 'stop'

        cons = self.dream(memory, profile, Mock(side_effect=model), now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        with patch.object(cons.evidence, '_apply_event_ops', side_effect=OSError('interrupted after revision')):
            self.assertEqual(cons.tick()['status'], 'apply_failed')
        now[0] = '2026-12-04T23:41:00+08:00'
        restarted = self.dream(memory, profile, cons.model, now_fn=budget.clock)
        self.assertEqual(restarted.tick()['cost_cny'], 0)
        self.assertEqual(restarted.tick()['reason'], 'no_new_material')
        self.assertEqual(cons.model.call_count, 1)

    def test_resumed_dream_checks_the_cited_ongoing_item_only(self):
        for change in ('delete', 'rewrite', 'unrelated'):
            with self.subTest(change=change):
                now = ['2026-12-01T23:40:00+08:00']
                _, _, budget, memory, profile, native = self.brain(now)
                self.hold(native, 'Garden', 'A bird landed on the fence.')
                item = dict(id='paper', text='Draw the birds in blue ink.', status='active',
                            sources=[], created_at=now[0], updated_at=now[0])
                profile.save_ongoing([item])

                def reply(messages, **kwargs):
                    shown, = json.loads(messages[-1]['content'])['existing_cognition']['ongoing']
                    update = dict(kind='rewrite', section='growth', text='I practice drawing birds in blue.',
                                  reason='Ongoing project.', evidence_refs=['ongoing:' + shown['id']])
                    return json.dumps({'cognition_updates': [update]}), 100, 12, 0, 'stop'

                model = Mock(side_effect=reply)
                cons = self.dream(memory, profile, model, now_fn=budget.clock)
                cons.update_settings({'enabled': True})
                with patch.object(cons.evidence, 'apply', side_effect=OSError('interrupted')):
                    self.assertEqual(cons.tick()['status'], 'apply_failed')
                if change == 'delete':
                    profile.save_ongoing([])
                elif change == 'rewrite':
                    profile.save_ongoing([dict(item, text='Photograph the trees.')])
                else:
                    profile.save_ongoing([item, dict(item, id='trip', text='Book a train.')])
                now[0] = '2026-12-02T23:40:00+08:00'
                resumed = self.dream(memory, profile, model, now_fn=budget.clock).tick()
                self.assertEqual((resumed['status'], resumed['cost_cny'], model.call_count), ('completed', 0, 1))
                self.assertEqual(resumed['results']['rejected_ungrounded'], int(change != 'unrelated'))
                self.assertEqual('drawing birds' in profile.status()['sections']['growth']['text'], change == 'unrelated')

    def test_delivery_during_recovery_invalidates_only_the_old_wake_version(self):
        now = ['2026-12-01T23:40:00+08:00']
        store, cfg, budget, memory, profile, _ = self.brain(now)
        started = now[0]
        tool = dict(tool='bubble_up', path='bubble_up', state='已暂缓', queued_ids=['bubble'])
        store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=started, result='搁置', note='Still waiting.',
                     tools=[tool], awaiting_delivery=True))

        def reply(messages, **kwargs):
            item, = json.loads(messages[-1]['content'])['autonomous_experiences']
            self.assertEqual(item['ok_tools'], [])
            update = dict(kind='rewrite', section='growth', text='I am waiting for delivery.',
                          reason=item['decision'], evidence_refs=[item['ref']])
            return json.dumps({'cognition_updates': [update]}), 100, 12, 0, 'stop'

        model = Mock(side_effect=reply)
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        with patch.object(cons.evidence, 'apply', side_effect=OSError('interrupted')):
            self.assertEqual(cons.tick()['status'], 'apply_failed')
        store.append(f'{cfg.id}/chat.jsonl', dict(role='assistant', message_id='bubble', content='Look!', autonomy_run_id=started))
        now[0] = '2026-12-02T23:40:00+08:00'
        restarted = self.dream(memory, profile, model, now_fn=budget.clock)
        result = restarted.tick()
        self.assertEqual((result['cost_cny'], model.call_count, result['results']['rejected_ungrounded']), (0, 1, 1))
        self.assertNotIn('waiting', profile.status()['sections']['growth']['text'])
        current, = restarted.select_batch(restarted._load_state(), restarted.settings())['autonomy_items']
        self.assertEqual(current['result'], '完成')

    def test_old_apply_retry_is_free_and_leaves_tonights_dream_available(self):
        now = ['2026-12-03T23:41:00+08:00']
        _, _, budget, memory, profile, native = self.brain(now)
        self.hold(native, 'Paint', 'We compared two shades of blue.')
        model = Mock(return_value=('{"cognition_updates":[]}', 120, 10, 0, 'stop'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        with patch.object(cons.evidence, 'apply', side_effect=OSError('disk full')):
            failed = cons.tick()
        self.assertEqual(failed['status'], 'apply_failed')
        now[0] = '2026-12-04T23:41:00+08:00'
        self.hold(native, 'Train', 'We missed the Oslo train.')
        restarted = self.dream(memory, profile, model, now_fn=budget.clock)
        self.assertEqual(restarted.tick()['cost_cny'], 0)
        restored = restarted.recent_runs()[0]
        self.assertTrue(restored['resumed_from_pending_commit'])
        self.assertEqual(restored['original_cost_cny'], failed['cost_cny'])
        self.assertEqual(restored['finished_at'], now[0])
        self.assertEqual(restarted.tick()['status'], 'completed')
        self.assertEqual(model.call_count, 2)

    def test_failed_wakes_do_not_displace_real_notes_or_trigger_dream(self):
        now = ['2026-12-03T23:41:00+08:00']
        store, cfg, budget, memory, profile, _ = self.brain(now)
        model = Mock(return_value=('{"cognition_updates":[]}', 120, 10, 0, 'stop'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        for i in range(6):
            store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=f'2026-12-01T10:0{i}:00+08:00',
                         result='失败', decision='A request was not sent.', tools=[]))
        self.assertEqual(cons.tick()['reason'], 'no_new_material')
        model.assert_not_called()
        for i, note in enumerate(('I drew a blue wing.', 'I finished the painting.')):
            store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=f'2026-12-03T10:0{i}:00+08:00',
                         result='搁置', note=note, tools=[]))
        self.assertEqual(cons.tick()['status'], 'completed')
        items = json.loads(model.call_args.args[0][-1]['content'])['autonomous_experiences']
        self.assertCountEqual([it['decision'] for it in items], ['I drew a blue wing.', 'I finished the painting.'])

    def test_dream_revises_one_shown_memory_without_creating_a_stage(self):
        now = [datetime.now(timezone(timedelta(hours=8))).date().isoformat() + 'T23:40:00+08:00']
        store, cfg, budget, memory, profile, native = self.brain(now)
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

        cons = self.dream(memory, profile, dream, now_fn=lambda: now[0])
        cons.update_settings({'enabled': True})
        result = cons.run_once(trigger='scheduled')
        self.assertTrue(seen, result)
        item = seen[0]
        self.assertEqual(cons.recent_runs()[0]['results']['event_revisions'],
                         [{'memory_ref': item['ref'], 'outcome': 'revised'}])
        read, _, _ = native.invoke('read_memory', {'memory_id': item['memory_id']})
        self.assertIn(revised, read, result)
        timeline, _, _ = native.invoke('memory_timeline', {'event_id': item['event_ref'][6:]})
        self.assertIn('of 1', timeline)
        self.assertIn('I thought she wanted advice.', timeline)
        now[0] = (datetime.fromisoformat(now[0]) + timedelta(days=1)).isoformat()
        restarted = self.dream(memory, profile, dream, now_fn=budget.clock)
        self.assertEqual(restarted.tick()['reason'], 'no_new_material')
        self.assertEqual(len(seen), 1)
        self.assertTrue(native.panel_edit(item['memory_id'], {'content': 'A new detail arrived.'})[0])
        self.assertEqual(restarted.tick()['status'], 'completed')
        self.assertIn('A new detail arrived.', str(seen[-1]))

    def test_deleted_quote_during_embedding_cannot_reach_story_or_profile(self):
        store, cfg, budget, memory, profile, native = self.brain()
        path = f'{cfg.id}/chat.jsonl'
        quote = 'Cotton paper at the west gate.'
        store.append(path, {'message_id': 'note', 'role': 'user', 'content': quote})
        saved = native.events.record('We chose a marker.', 'Meeting', source={'kind': 'chat', 'message_ids': ['note']})

        def model(messages, **kwargs):
            item = json.loads(messages[-1]['content'])['new_experiences'][0]
            ref = item['source_chat']['ref']
            return json.dumps({
                'event_revisions': [dict(memory_ref=item['ref'], story=quote, reason='The marker.')],
                'cognition_updates': [dict(section='facts', kind='rewrite', text=quote, evidence_refs=[ref], reason='The marker.')],
            }), 120, 30, 0, 'stop'

        def withdraw(_):
            store.remove_records(path, [0], preserve_before=0)

        memory.embedder = lambda: withdraw
        results = self.dream(memory, profile, model, now_fn=budget.clock).run_once(force=True)['results']
        self.assertEqual(results['event_revisions'][0]['outcome'], 'conflict')
        self.assertEqual(results['rejected_ungrounded'], 1)
        self.assertEqual(memory.content_for(saved['memory_id']), 'We chose a marker.')
        self.assertNotIn(quote, profile.read()['facts']['text'])

    def test_revision_origins_survive_rephrasing_but_cannot_close_a_later_stage(self):
        store, cfg, budget, memory, profile, native = self.brain()
        for mid, text in [('old', 'All done.'), ('new', 'Next week again.')]:
            store.append(f'{cfg.id}/chat.jsonl', {'role': 'user', 'message_id': mid, 'content': text})
        events, dream = native.events, self.dream(memory, profile, now_fn=budget.clock)
        saved = events.record('Done.', 'Meeting', source={'kind': 'chat', 'message_ids': ['old']})
        eid, mid = saved['event_id'], saved['memory_id']
        self.assertEqual(events.revise(eid, 'Back on.', source={'kind': 'chat', 'message_ids': ['new']}), 'revised')
        self.assertEqual(events.revise(eid, 'Still on.'), 'revised')
        events.record('Booking needed.', 'Meeting', event_id=eid, source={'kind': 'chat', 'message_ids': ['assistant']})
        cards = dream.evidence.memories(mid)
        dream.evidence.source_chats(cards)
        self.assertEqual(cards[0]['chat_refs'], ['chat:new'])
        self.assertFalse(cards[0]['ending_evidence'])
        refs = ['event:' + eid, 'memory:' + mid]
        self.assertEqual(profile._evaluate_sources(refs)['valid_origin_count'], 1)
        store.remove_records(f'{cfg.id}/chat.jsonl', [1], preserve_before=0)
        self.assertEqual(profile._evaluate_sources(refs)['valid_origin_count'], 0)

    def test_merged_source_keeps_only_its_own_proof(self):
        store, cfg, _, _, profile, native = self.brain()
        route = f'{cfg.id}/chat.jsonl'
        for key in ('East', 'West'):
            store.append(route, dict(role='user', message_id=key, content=key + ' station.',
                                     time='2026-12-03T23:30:00+08:00'))
            native.events.record(key + ' station in Oslo.', key, source={'kind': 'chat', 'message_ids': [key]})
        text, status, _ = native.invoke('recall', {'query': 'station'})
        self.assertEqual(status, '成功', text)
        ids = {title: mid for mid, title in re.findall(r'Memory ID: (\w+) \| Title: (East|West)', text)}
        reply, status, _ = native.invoke('hold', {'target_id': ids['East'], 'merge_ids': [ids['West']],
                                                  'content': 'We visited two stations.'})
        self.assertEqual(status, '成功', reply)
        source = ['memory:' + ids['West']]
        self.assertEqual([r['id'] for r in profile._evaluate_sources(source)['raw_origins']], ['chat:West'])
        store.remove_records(route, [1])
        self.assertFalse(profile._evaluate_sources(source)['raw_origins'])

    def test_dream_batch_does_not_lose_an_older_events_evidence(self):
        _, _, _, memory, profile, native = self.brain()
        event = native.events.record('A boat trip.', 'Trip')
        _record_user_evidence(self.dream(memory, profile), event['event_id'], 'trip', 'A boat trip.')
        memory.brain_authority.write_event_rows(lambda db: db.executemany(
            "INSERT INTO event_ledger(ledger_seq,kind,source_file,event_id,payload_json) "
            "VALUES(?,'stage-evidence','__live__','other','{}')", [(n,) for n in range(10, 1020)]))
        card, = read_dream_memories(memory.brain_authority.db_path)
        self.assertIn('chat:trip', card['chat_refs'])

    def test_edited_suffix_cannot_reuse_a_clipped_stage_quote(self):
        store, cfg, _, memory, profile, native = self.brain()
        now = datetime.now().astimezone()
        path = f'{cfg.id}/chat.jsonl'
        prefix = 'a' * native.events.settings['evidence_chars']
        store.append(path, dict(role='user', message_id='quote', content=prefix + 'yes', time=now.isoformat()))
        card = native.events.record('A boat trip.', 'Trip', at=now.isoformat())
        dream = self.dream(memory, profile)

        def origins():
            item, = dream.evidence.memories(card['memory_id'])
            dream.evidence.source_chats([item])
            return item['chat_refs']

        self.assertIn('chat:quote', origins())
        store.update_record(path, 0, dict(content=prefix + 'no', edited_at=(now + timedelta(minutes=1)).isoformat()))
        self.assertNotIn('chat:quote', origins())
        self.assertNotIn(prefix, native.events.timeline(card['event_id'])[0])

    def test_merge_keeps_current_sources_but_cannot_retroactively_confirm_an_old_claim(self):
        store, cfg, _, memory, profile, native = self.brain()
        events, dream = native.events, self.dream(memory, profile)
        for mid, text in [('old', 'Old dock.'), ('new', 'New dock.'), ('target', 'Oslo train.')]:
            store.append(f'{cfg.id}/chat.jsonl', {'role': 'user', 'message_id': mid, 'content': text,
                                                 'time': '2026-12-03T23:30:00+08:00'})
        source = events.record('Old dock.', 'Boat', source={'kind': 'chat', 'message_ids': ['old']})
        mid = source['memory_id']
        self.assertEqual(events.revise(source['event_id'], 'New dock.', source={'kind': 'chat', 'message_ids': ['new']}), 'revised')
        target = events.record('Oslo train.', 'Rail', source={'kind': 'chat', 'message_ids': ['target']})
        self.assertEqual(events.revise(target['event_id'], 'Oslo train to new dock.', merge_sources={mid: memory.content_for(mid)}), 'revised')
        cards = dream.evidence.memories(target['memory_id'])
        dream.evidence.source_chats(cards)
        self.assertCountEqual(cards[0]['chat_refs'], ['chat:new', 'chat:target'])
        self.assertFalse(cards[0]['ending_evidence'])
        refs = ['memory:' + target['memory_id']]
        self.assertEqual(profile._evaluate_sources(refs)['valid_origin_count'], 2)
        self.assertEqual(profile._evaluate_sources(refs, cited_at='2026-12-03T23:00:00+08:00')['valid_origin_count'], 0)

    def test_nightly_noop_preserves_history_without_rebilling_or_waiting_a_night(self):
        now = ['2026-12-03T16:00:00+08:00']
        store, cfg, budget, memory, profile, native = self.brain(now)
        self.hold(native, 'Quiet walk', 'We walked by the river and talked about winter.')
        model = Mock(return_value=('{"cognition_updates":[]}', 120, 20, 0, 'stop'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        self.assertEqual(cons.tick()['reason'], 'outside_dream_window')
        cons.control('skip')
        now[0] = '2026-12-03T23:40:00+08:00'
        self.assertEqual(cons.tick()['reason'], 'skipped_night')
        model.assert_not_called()
        state = cons._load_state()
        state['experience_candidates'] = [{'id': 'legacy-p7', 'status': 'confirmed'}]
        cons._save_state(state)
        now[0] = '2026-12-04T23:45:00+08:00'
        self.completed(cons)
        self.assertNotIn('legacy-p7', str(model.call_args))
        self.assertEqual(cons._load_state()['experience_candidates'], state['experience_candidates'])
        with patch.object(cons.evidence, 'snapshot', side_effect=AssertionError):
            self.assertEqual(cons.tick()['reason'], 'no_new_material')
        model.assert_called_once()
        self.hold(native, 'Oslo call', 'We discussed the Oslo conference schedule.')
        self.completed(cons)
        self.assertEqual(model.call_count, 2)

    def test_dream_relates_event_updates_cognition_and_preserves_history(self):
        store, cfg, budget, memory, profile, native = self.brain()

        # Old event & initial understanding.
        self.hold(native, 'Project plan', 'On Dec 1 I thought Lan wanted the long report first.',
            why_remembered='Plan')
        old_eid = next(iter(native.events.events()))
        revised_story = 'I thought Lan wanted the long report first. What mattered to me was not leaving her waiting.'
        self.assertEqual(native.events.revise(old_eid, revised_story), 'revised')

        # Later separate memory that actually continues the same matter.
        self.hold(native, 'Oslo conference follow-up',
            'On Dec 3 after the Oslo conference Lan said she actually prefers a short summary before any report.',
            why_remembered='Clarified preference')
        new_eid = [eid for eid in native.events.events() if eid != old_eid][0]
        new_mid = native.events.events()[new_eid]['memory_id']

        stage, = native.events.stages(new_eid)
        fixture_event_append(native.events.memory, 'event-stages',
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
                'cognition_updates': [rewrite('growth', lan_line + '\n\nLan prefers a short summary first, then details if needed.',
                                              new_mid, 'Dec 3 follow-up changed my understanding.')],
                'event_moves': [{'memory_ref': new['ref'], 'to_event_ref': old['event_ref'], 'story': revised,
                                 'reason': 'Both are about how Lan wants project updates.'}],
                'event_closures': [],
            }), 150, 40, 0, 'stop'

        cons = self.dream(memory, profile, dream_model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        out = self.completed(cons)
        self.assertEqual(out['results']['event_moves'][0]['outcome'], 'moved')

        # New understanding enters next-turn chat context; Lan-authored line is preserved.
        ctx = profile.build_prompt()['stable'] or ''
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
        self.hold(native, 'Oslo locked note', 'Locked note about Oslo.', why_remembered='Locked')
        locked_eid = [eid for eid in native.events.events() if eid not in (old_eid, new_eid)][0]
        locked_mid = native.events.events()[locked_eid]['memory_id']
        native.sidecar.set_locked(locked_mid, True)
        self.assertEqual(cons.evidence.events().attach_memory(locked_mid, old_eid, why='try locked'), 'locked')

    def test_dream_does_not_replace_a_correction_hidden_by_the_old_story(self):
        store, cfg, budget, memory, profile, native = self.brain()
        self.hold(native, 'The report', 'She wanted the long report.')
        target, = native.events.events().values()
        mid = target['memory_id']
        self.assertEqual(native.invoke('recall', {'query': 'report'})[1], '成功')
        corrected = 'I learned she wanted the summary instead.'
        # Simulate a pre-fix trace: only the projection was updated.
        memory.brain_authority.call('trace_mem', {
            'bucket_id': mid, 'content': corrected, 'edit_reason': 'Correct my misunderstanding',
        })
        self.assertEqual(memory.content_for(mid), corrected)
        self.assertEqual(native.events.events()[target['event_id']]['story'], 'She wanted the long report.')
        self.hold(native, 'Oslo conference', 'I followed up at the Oslo conference.')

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

        cons = self.dream(memory, profile, dream_model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        result = self.completed(cons)
        self.assertEqual(result['results']['event_moves'][0]['outcome'], 'needs_full_revision')
        self.assertEqual(memory.content_for(mid), corrected)
        self.assertEqual(len(native.events.visible_events()), 2)

    def test_revision_never_promotes_an_older_quote_after_the_last_user_line_disappears(self):
        store, cfg, _, memory, profile, native = self.brain()
        cons = self.dream(memory, profile)
        self.hold(native, 'Router', 'Fixed.')
        eid, = native.events.events()
        _record_user_evidence(cons, eid, 'old', 'Fixed.')
        for mid, text in [('old', 'Fixed.'), ('first', 'Done.'), ('last', 'Broken again.'), ('reply', 'OK.')]:
            store.append(f'{cfg.id}/chat.jsonl', {'message_id': mid, 'content': text, 'role': 'assistant' if mid == 'reply' else 'user'})
        source = {'kind': 'chat', 'message_ids': ['first', 'last', 'reply']}
        self.assertEqual(native.events.revise(eid, 'Reopened.', source=source), 'revised')
        def sent():
            return dream_batch.build_payload(cons.select_batch(cons._load_state(), cons.settings()), as_of=cons._now())['new_experiences'][0]
        item = sent()
        self.assertEqual(item['ending_evidence'], {'chat:last': 'Broken again.'})
        self.assertEqual(item['user_chat_refs'], ['chat:last', 'chat:first'])
        (store.root / cfg.id / 'chat.jsonl').write_text('{"role":"user","message_id":"first","content":"Done."}\n', encoding='utf8')
        item = sent()
        self.assertNotIn('ending_evidence', item)
        self.assertNotIn('source_chat', item)

    def test_deleting_the_only_memory_source_rechecks_confirmed_relationship_notes(self):
        store, cfg, budget, memory, _, native = self.brain()
        profile = Chat(cfg, store, budget, Mock(), memory=memory).profile
        self.hold(native, 'Report', 'Start with the summary.')
        event, = native.events.events().values()
        mid, quote = event['memory_id'], 'Start with the summary.'
        store.append(f'{cfg.id}/chat.jsonl', {'message_id': 'pref', 'role': 'user', 'content': quote})
        _record_user_evidence(self.dream(memory, profile), event['event_id'], 'pref', quote)
        self.assertEqual(add_note(profile, 'relationship', quote, status='confirmed', sources=['memory:' + mid])[1], '成功')
        self.assertEqual(profile.read()['relationship']['items'][0]['status'], 'confirmed')
        self.assertTrue(native.panel_delete(mid)[0])
        self.assertEqual(profile.read()['relationship']['items'][0]['status'], 'uncertain')

    def test_long_closure_quote_cannot_stall_a_wake_or_close_from_an_unseen_quote(self):
        now = ['2026-12-01T23:41:00+08:00']
        store, cfg, budget, memory, profile, native = self.brain(now)
        cfg.provider['max_input_tokens'] = 8192
        self.hold(native, 'Ferry', 'We compared timetables.')
        eid, = native.events.events()
        quote = '我们刚才谈到的轮渡已经订好了。' * 500
        store.append(f'{cfg.id}/chat.jsonl', dict(message_id='boat', role='user', content=quote))
        store.append(f'{cfg.id}/autonomy.jsonl', dict(started_at=now[0], note='I sketched the boat.'))
        closure = dict(event_ref='event:' + eid, evidence_ref='chat:boat', evidence_quote=quote, reason='Booked.')
        model = Mock(return_value=(json.dumps(dict(cognition_updates=[], event_closures=[closure]), ensure_ascii=False),
                                   200, 10, 0, 'stop'))
        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        _record_user_evidence(cons, eid, 'boat', quote)
        cons.update_settings({'enabled': True})
        self.assertEqual(cons.tick()['reason'], 'payload_too_large')
        model.assert_not_called()
        self.assertEqual(cons.status()['effective']['paused_items'], 1)
        now[0] = '2026-12-02T00:10:00+08:00'
        result = self.completed(cons)
        self.assertEqual(result['inputs']['new_memory_ids'], [])
        self.assertEqual(len(result['inputs']['autonomy_ids']), 1)
        self.assertEqual(result['results']['rejected_ungrounded'], 1)
        self.assertEqual(native.events.events()[eid]['status'], 'open')

    def test_closed_finished_event_is_cold_in_auto_recall_but_searchable_on_demand(self):
        store, cfg, budget, memory, profile, native = self.brain()
        body = 'On Nov 20 we fixed the old router DNS issue completely.'
        self.hold(native, 'Old router setup', body, why_remembered='Resolved')
        eid, = native.events.events()
        mid = native.events.events()[eid]['memory_id']
        ref, quote = 'router-finished', 'We got the router working yesterday, so I took it off the list.'
        proposal = {'event_closures': [{'event_ref': f'event:{eid}', 'evidence_ref': f'chat:{ref}',
                                       'evidence_quote': quote, 'reason': quote}]}

        def close_model(messages, **kwargs):
            payload = json.loads(messages[-1]['content'])
            self.assertEqual(payload['new_experiences'][0]['ending_evidence'], {f'chat:{ref}': quote})
            return json.dumps({'cognition_updates': [], **proposal}), 120, 25, 0, 'stop'

        cons = self.dream(memory, profile, close_model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        _record_user_evidence(cons, eid, ref, quote)
        row = {'message_id': ref, 'role': 'user', 'content': quote}
        missing = cons.select_batch(cons._load_state(), cons.settings())
        self.assertNotIn(ref, str(dream_batch.build_payload(missing, as_of=cons._now())))
        store.append(f'{cfg.id}/chat.jsonl', row)
        batch = cons.select_batch(cons._load_state(), cons.settings())
        sent = dream_batch.fit_messages('dream', batch, 20000, as_of=cons._now(), calibration=0.4)[-1]
        for edit in ({'recalled': True}, {'content': 'The router issue is still open.'}, {}):
            (store.root / cfg.id / 'chat.jsonl').write_text(json.dumps({**row, **edit}) + '\n', encoding='utf8')
            if not edit:  # Exact original quote, superseded by newer event-side evidence.
                _record_user_evidence(cons, eid, 'router-back', 'The router issue is happening again.')
            summary, _ = cons.evidence.apply(dict(proposal, cognition_updates=[]), sent, totals=cons._load_state()['totals'])
            self.assertEqual(summary['event_closures'][0]['outcome'], 'stale')
            self.assertEqual(native.events.events()[eid]['status'], 'open')
        _record_user_evidence(cons, eid, ref, quote)
        out = self.completed(cons)
        self.assertEqual(out['results']['event_closures'][0]['outcome'], 'closed')
        ev = native.events.events()[eid]
        self.assertEqual((ev['status'], ev.get('closed_reason')), ('closed', CLOSED_FINISHED))
        self.assertTrue(is_finished(ev))
        self.assertFalse(is_retired(ev) or memory.is_archived(mid))

        memory.opening = [{'id': mid, 'title': '', 'body': body}]
        self.assertFalse(any(mid in blk['content'] for blk in memory.context('router DNS')))
        self.assertIn(eid, [event['event_id'] for event in native.events.visible_events()])
        result, state, _ = native.invoke('recall', {'query': 'router DNS'})
        self.assertEqual(state, '成功')
        self.assertIn(mid, result)
        self.assertIn('fixed the old router DNS issue', result)
        found = result.split('memory_timeline event_id: ', 1)[1].split(']', 1)[0]
        self.assertEqual(eid, found)
        result, state, _ = native.invoke('memory_timeline', {'event_id': found})
        self.assertEqual(state, '成功')
        self.assertIn('fixed the old router DNS issue', result)

        fixture_event_append(native.events.memory, 'event-stages', {
            'stage_id': 's-dream-pending', 'event_id': eid, 'state': 'pending',
            'at': '2026-12-04T00:00:00+08:00', 'text': 'The router DNS blinked again.', 'event_row': ev,
        })
        self.assertEqual(native.events.retry_pending(), 1)
        self.assertEqual(len(native.events.stages(eid)), 2)
        reopened = native.events.events()[eid]
        self.assertEqual(reopened['status'], 'open')
        self.assertNotIn('closed_reason', reopened)
        native.sidecar._add(mid, 'lan_edit')
        self.assertEqual(cons.evidence.events().close_event(eid, 'Try to close after an edit'), 'edited')
        self.assertFalse(is_finished(native.events.events()[eid]))

    def test_invalid_model_configuration_finishes_run_without_dispatch(self):
        from types import SimpleNamespace

        store, cfg, budget, memory, profile, native = self.brain()
        native.invoke('hold', {'title': 'Morning coffee', 'content': 'Lan tried a new pour-over bean.',
                               'why_remembered': 'Daily life'})
        cfg.models = SimpleNamespace(blocked=True)
        model = Mock()
        cons = self.dream(memory, profile, model)
        cons.update_settings({'enabled': True})
        failed = cons.run_once(force=True)
        self.assertEqual(failed['reason'], 'model_unavailable')
        self.assertIsNone(cons._load_state()['in_flight'])
        self.assertEqual(cons._load_state()['runs_today'], 0)
        model.assert_not_called()

    def test_failure_and_apply_interruption_follow_m1_recovery(self):
        store, cfg, budget, memory, profile, native = self.brain()
        self.hold(native, 'Morning coffee', 'On Dec 3 Lan tried a new pour-over bean.',
            why_remembered='Daily life')
        mid = next(iter(native.events.events().values()))['memory_id']

        # 1. RequestNotSent releases reservation and sets failure backoff (not treated as completed).
        def fail_model(messages, **kwargs):
            raise RequestNotSent('offline')

        cons = self.dream(memory, profile, fail_model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        failed = cons.run_once(trigger='scheduled')
        self.assertFalse(failed['ok'])
        self.assertEqual(failed['reason'], 'request_not_sent')
        self.assertEqual(failed['cost_cny'], 0.0)

        # 2. Apply failure preserves pending_commit and resumes at ¥0 without re-calling the model.
        model_calls = []

        def ok_model(messages, **kwargs):
            model_calls.append(messages)
            return json.dumps({
                'cognition_updates': [rewrite('facts', 'Lan likes trying new pour-over coffee beans.', mid, 'Observed on Dec 3.')],
                'event_moves': [], 'event_closures': [],
            }), 120, 30, 0, 'stop'

        cons2 = self.dream(memory, profile, ok_model, now_fn=budget.clock)
        with patch.object(cons2.evidence, 'apply', side_effect=RuntimeError('disk glitch')):
            interrupted = cons2.run_once(trigger='scheduled', force=True)
        self.assertFalse(interrupted['ok'])
        self.assertEqual(interrupted['status'], 'apply_failed')
        self.assertEqual(len(model_calls), 1)

        resumed = cons2.run_once(trigger='scheduled', force=True)
        self.assertTrue(resumed['ok'], resumed)
        self.assertEqual(resumed['cost_cny'], 0.0)
        self.assertTrue(resumed['resumed_from_pending_commit'])
        self.assertEqual(len(model_calls), 1)
        self.assertIn('pour-over coffee beans', profile.build_prompt()['stable'] or '')

    def test_pending_dream_cannot_restore_erased_facts_or_drop_unrelated_growth(self):
        _, _, budget, memory, profile, native = self.brain()
        self.hold(native, 'Paper', 'Cotton paper is my favourite.')
        self.hold(native, 'Friday', 'At 3am she drew a poster for the Oslo conference.')

        def model(messages, **kwargs):
            cards = {m['title']: m for m in json.loads(messages[-1]['content'])['new_experiences']}
            updates = [dict(kind='rewrite', section=section, text=cards[title]['excerpt'],
                            evidence_refs=[cards[title]['ref']], reason='From the note.')
                       for title, section in [('Paper', 'facts'), ('Friday', 'growth')]]
            return json.dumps({'cognition_updates': updates}), 120, 30, 0, 'stop'

        dream = self.dream(memory, profile, model, now_fn=budget.clock)
        with patch.object(dream.evidence, 'apply', side_effect=OSError('interrupted')):
            self.assertEqual(dream.run_once(force=True)['status'], 'apply_failed')
        mid = next(m['memory_id'] for m in native.events.events().values() if m['title'] == 'Paper')
        self.assertTrue(native.panel_delete(mid)[0])
        offline = Mock(side_effect=AssertionError('must not redispatch'))
        resumed = self.dream(memory, profile, offline, now_fn=budget.clock).run_once(force=True)
        offline.assert_not_called()
        self.assertEqual(resumed['results']['rejected_ungrounded'], 1)
        self.assertNotIn('Cotton paper', profile.build_prompt()['stable'])
        self.assertIn('Oslo conference', profile.build_prompt()['stable'])

    def test_dream_writes_new_revises_and_merges_relationship_notes(self):
        store, cfg, budget, memory, profile, native = self.brain()
        _, state, _ = native.invoke('hold', {'title': 'A shared preference',
            'content': 'Lan prefers a short summary before the long report.', 'why_remembered': 'Changed'})
        self.assertEqual('成功', state)
        event, = native.events.events().values()
        memory_ref = f"memory:{event['memory_id']}"
        a, b, c, d = ('她喜欢先看短摘要。', '她不喜欢被追问行程。', '她忙时别连发。', '重要的事当面说。')
        protected = 'Lan 锁定的关系约定：不要改这一条。'
        new, revised, merged = ('短摘要放在长报告前。', '先看一页短摘要。', '别连发，重要的事当面说。')
        for note in (a, b, c, d):
            self.assertEqual('成功', add_note(profile, 'relationship', note, status='uncertain')[1])
        profile.save_relationship(profile.read()['relationship']['items'] + [{
            'id': 'lan-locked', 'text': protected, 'status': 'confirmed', 'locked': True,
            'sources': [memory_ref],
        }])

        def model(messages, **kwargs):
            payload = json.loads(messages[-1]['content'])
            notes = {row['text']: row for row in payload['existing_cognition']['relationship']}
            ref = payload['new_experiences'][0]['ref']
            self.assertTrue(notes[protected]['locked'])
            self.assertEqual(notes[protected]['sources'], [ref])
            updates = [
                {'kind': 'revision', 'text': '不应保存的改动。', 'replace_id': notes[protected]['id']},
                {'kind': 'new', 'text': new},
                {'kind': 'revision', 'text': revised, 'replace_id': notes[a]['id']},
                {'kind': 'revision', 'text': merged, 'replace_id': notes[c]['id'], 'retire_ids': [notes[d]['id']]},
            ]
            return json.dumps({'cognition_updates': [
                {**update, 'section': 'relationship', 'reason': 'A later preference clarified the earlier one.',
                 'evidence_refs': [ref], 'claim_status': 'uncertain'}
                for update in updates
            ]}), 150, 40, 0, 'stop'

        cons = self.dream(memory, profile, model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})
        self.completed(cons)
        items = profile.read()['relationship']['items']
        self.assertEqual({row['text'] for row in items if row['status'] != 'outdated'},
                         {protected, b, new, revised, merged})
        self.assertEqual({row['text'] for row in items if row['status'] == 'outdated'}, {a, c, d})

        by_id = {row['id']: row['text'] for row in items}
        history = cons.status()['recent_runs'][0]['results']['cognition_updates']
        accepted = {row['item_id'] for row in history
                    if row['kind'] == 'revision' and row['governance_outcome'] == 'accepted'}
        self.assertTrue(all('text' not in row and 'replace_old_text' not in row for row in history))
        self.assertEqual({by_id[ref]: {row['text'] for row in items if row.get('superseded_by') == ref}
                          for ref in accepted}, {revised: {a}, merged: {c, d}})


    def test_dream_accepts_but_does_not_reemit_retired_output_fields(self):
        change = rewrite('facts', 'Lan drinks tea in the morning.', 'm1', 'Observed across chats.')
        parsed = parse_consolidation_output(json.dumps({
            'cognition_updates': [change], 'experience_candidates': [{'summary': 'old'}],
            'importance_proposals': [{'memory_id': 'm1', 'proposed_importance': 10}],
        }))
        self.assertEqual(len(parsed['cognition_updates']), 1)
        self.assertEqual(set(parsed), {'cognition_updates', 'event_moves', 'event_closures', 'event_revisions'})

    def test_select_batch_boosts_sidecar_linked_historical_anchor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = ['2026-12-01T10:00:00+08:00']
            store, cfg, budget, memory, profile, native = _make_native(root, now_ref=now)
            self.addCleanup(memory.__exit__, None, None, None)
            self.hold(native, 'Alpha notebook', 'Bought an orange stationery notebook at the corner shop.',
                why_remembered='Everyday note', importance=4)
            now[0] = '2026-12-09T23:30:00+08:00'
            self.hold(native, 'Oslo rainfall',
                'Unexpected thunder shower started near Oslo harbour at midnight.',
                why_remembered='Weather log', importance=4)

            db_path = root / 'data' / cfg.id / 'brain.db'
            with closing(sqlite3.connect(db_path)) as conn:
                ids = [r[0] for r in conn.execute('SELECT id FROM memories ORDER BY created ASC, id ASC')]
                self.assertEqual(len(ids), 2)
                old_id, new_id = ids[0], ids[1]
                conn.execute("UPDATE events SET status='uncertain' WHERE memory_id=?", (old_id,))
                conn.commit()
            native.sidecar.link(new_id, old_id)

            cons = self.dream(memory, profile, lambda *a, **kw: ('{}', 0, 0, 0, 'stop'), now_fn=lambda: '2026-12-09T23:30:00+08:00')
            memories = cons.evidence.memories()
            by_id = {m['id']: m for m in memories}
            self.assertIn(old_id, by_id[new_id]['links'])
            self.assertIn(new_id, by_id[old_id]['links'])

            state = cons._load_state()
            state['processed_memories'][old_id] = by_id[old_id]['fingerprint']
            batch = cons.select_batch(state, cons.settings())
            self.assertEqual([m['id'] for m in batch['new_memories']], [new_id])
            self.assertIn(old_id, [m['id'] for m in batch['anchor_memories']])


    def test_growth_fact_from_quote_and_tight_rewrite_collapses_blank_lines(self):
        store, cfg, budget, memory, profile, native = self.brain(['2026-12-04T23:45:00+08:00'])
        def seed_quote(mid, title, body, quote):
            def save(db):
                brain_writer.apply_create_memory(db, {'id': mid, 'body': body, 'title': title, 'type': 'story',
                                                      'importance': 7, 'domain': [], 'tags': ['growth-test']})
                db.execute("INSERT INTO quotes(memory_id, ord, speaker, text) VALUES(?,0,'user',?)", (mid, quote))
            memory.brain_authority.write_event_rows(save)

        seed_quote('mem-fact', 'Sunday boundary', 'Lan said she keeps Sundays free from work calls.',
                   'I keep Sundays free from work calls.')
        cons = self.dream(memory, profile, now_fn=lambda: '2026-12-04T23:45:00+08:00')
        cons.update_settings({'enabled': True})
        fact_text = 'Lan 周日不接工作电话。'
        fact = rewrite('facts', fact_text, 'mem-fact', 'Lan explicitly stated the boundary')
        cons.model = Mock(return_value=(json.dumps({'cognition_updates': [dict(fact, replace_old_text='')]}, ensure_ascii=False), 100, 80, 0, 'stop'))
        r1 = cons.run_once(trigger='manual', force=True)
        self.assertTrue(r1.get('ok'), r1)
        self.assertIn(fact_text, profile.build_prompt()['stable'])
        self.assertEqual(r1['results']['cognition_updates'][0]['effective_status'], 'effective_learned')
        seed_quote('mem-tight', '成长区精简整理', 'growth 满了要先精简合并再写新的。', 'growth 满了要先精简合并再写新的')
        filler_old = 'Old repeated note: ' + ('word ' * 560) + 'end.'
        filler_tail = 'Keep tail: ' + ('item ' * 20) + 'ok.'
        add_note(profile, 'growth', filler_old)
        add_note(profile, 'growth', filler_tail)
        new_note = 'New lesson: ' + ('step ' * 25) + 'done.'
        compact_old = 'Condensed old note: run checks before shipping.'
        growth = rewrite('growth', '\n\n\n'.join((compact_old, filler_tail, new_note)), 'mem-tight', 'compress the old paragraph')
        cons.model = Mock(return_value=(json.dumps({'cognition_updates': [growth]}, ensure_ascii=False), 100, 80, 0, 'stop'))
        r2 = cons.run_once(trigger='manual', force=True)
        self.assertTrue(r2.get('ok'), r2)
        self.assertEqual(profile.status(with_text=True)['sections']['growth']['text'],
                         '\n\n'.join((compact_old, filler_tail, new_note)))


    def test_id_only_chat_source_is_checked_against_creation_at_selection_and_apply(self):
        store, cfg, _, memory, profile, _ = self.brain(['2026-12-04T23:45:00+08:00'])
        dream, path = self.dream(memory, profile), f'{cfg.id}/chat.jsonl'
        store.append(path, dict(role='user', message_id='dock', content='Old dock.', edited_at='2026-12-04T09:00:00Z'))

        def seed(db):
            brain_writer.apply_create_memory(db, {'id': 'trip', 'title': 'Trip', 'body': 'A boat.',
                                                 'created': '2026-12-04T18:00:00+08:00'})
            db.execute("INSERT INTO sources(memory_id,ord,kind,ref) VALUES('trip',0,'chat','dock')")

        memory.brain_authority.write_event_rows(seed)
        cards = dream.evidence.memories('trip')
        dream.evidence.source_chats(cards)
        self.assertEqual(cards[0]['chat_refs'], ['chat:dock'])
        store.update_record(path, 0, {'edited_at': '2026-12-04T11:00:00Z'})
        self.assertFalse(dream.evidence._evidence_current({'trip': cards[0]}, ['chat:dock']))
        store.update_record(path, 0, {'content': 'New dock.'})
        cards = dream.evidence.memories('trip')
        dream.evidence.source_chats(cards)
        self.assertFalse(cards[0]['chat_refs'])

    def test_read_dream_memories_list_ids_does_not_lose_evidence_over_2000_sources(self):
        _, _, _, memory, _, _ = self.brain(['2026-12-04T23:45:00+08:00'])
        db_path = memory.brain_authority.db_path
        with closing(sqlite3.connect(db_path)) as conn:
            brain_writer.apply_create_memory(conn, {
                'id': 'anchor-target', 'body': 'Shared walk by the river.',
                'title': 'River walk', 'type': 'story', 'importance': 7, 'domain': [], 'tags': [],
            })
            conn.executemany(
                'INSERT INTO sources(memory_id, ord, kind, ref) VALUES(?,?,?,?)',
                [(f'noise-{i}', 0, 'chat', f'm-noise-{i}') for i in range(2100)]
                + [('anchor-target', 0, 'chat', 'm-anchor-hit')],
            )
            conn.commit()
            brain_writer.refresh_digest(conn)

        rows = read_dream_memories(db_path, ['anchor-target'])
        self.assertEqual([r['id'] for r in rows], ['anchor-target'])
        self.assertIn('chat:m-anchor-hit', rows[0]['chat_refs'])
        self.assertIn('chat:m-anchor-hit', read_dream_memories(db_path)[0]['chat_refs'])

    def test_experience_links_batches_bfs_layers(self):
        _, _, _, memory, _, _ = self.brain(['2026-12-04T23:45:00+08:00'])
        db_path = memory.brain_authority.db_path
        with closing(sqlite3.connect(db_path)) as conn:
            for i in range(5):
                brain_writer.apply_create_memory(conn, {
                    'id': f'chain-{i}', 'body': f'step {i}',
                    'title': f'step {i}', 'type': 'story', 'importance': 5, 'domain': [], 'tags': [],
                })
            for i in range(4):
                if conn.execute("SELECT 1 FROM meta WHERE key='continuations_v1'").fetchone():
                    conn.execute(
                        "INSERT INTO relations(memory_id, type, target_id, ord) VALUES(?, 'continuation', ?, 0)",
                        (f'chain-{i}', f'chain-{i+1}'),
                    )
                else:
                    conn.execute(
                        'INSERT OR REPLACE INTO sidecar_state(memory_id, locked, links_json, sources_json, merged_into) '
                        'VALUES(?,0,?,?,NULL)',
                        (f'chain-{i}', json.dumps([f'chain-{i+1}']), '[]'),
                    )
            conn.commit()
            brain_writer.refresh_digest(conn)

        with BrainRead(db_path) as reader:
            calls = []
            orig_exec = reader.connection.execute

            class CountingConn:
                def __getattr__(self, name):
                    return getattr(orig_exec.__self__, name)

                def execute(self, sql, *args, **kwargs):
                    if 'nearby_continuations' in sql or 'WITH wanted AS' in sql:
                        calls.append(sql)
                    return orig_exec(sql, *args, **kwargs)

            reader.connection = CountingConn()
            chains = reader.experience_links(['chain-0', 'chain-4'], chains=True)
        self.assertEqual(chains['chain-0'], ['chain-0', 'chain-1', 'chain-2', 'chain-3', 'chain-4'])
        self.assertEqual(chains['chain-4'], ['chain-4', 'chain-3', 'chain-2', 'chain-1', 'chain-0'])
        self.assertLessEqual(len(calls), 3)


    def test_budget_query_and_recovery_failures_log_without_leaking_or_reporting_zero(self):
        from veil.core.agent_types import UserError

        _, _, budget, memory, profile, native = self.brain()
        self.hold(native, 'Quiet walk', 'We talked quietly about winter.', why_remembered='Warm memory')
        dispatched = []

        def fake_model(messages, **kwargs):
            dispatched.append(messages)
            return '{}', 10, 5, 0, 'stop'

        cons = self.dream(memory, profile, fake_model, now_fn=budget.clock)
        cons.update_settings({'enabled': True})

        with patch.object(budget, 'category_totals', side_effect=OSError('secret-api-key-999 /private/path')):
            with self.assertLogs('veil.brain.cognitive_consolidation', level='WARNING') as captured:
                st = cons.status()
        self.assertIsNone(st['budget']['spent_cny'])
        self.assertIsNone(st['budget']['remaining_cny'])
        self.assertTrue(st['budget'].get('unavailable'))
        self.assertEqual(st['effective']['code'], 'budget_unavailable')
        from veil.system.diagnostics import _consolidation_module
        diag_mod = _consolidation_module(st)
        self.assertEqual(diag_mod['state'], 'attention')
        joined = '\n'.join(captured.output)
        self.assertIn('Dream budget category totals query failed (OSError)', joined)
        self.assertNotIn('secret-api-key-999', joined)
        self.assertNotIn('/private/path', joined)

        with patch.object(budget, 'fit_request', side_effect=UserError('ledger unreadable')):
            res = cons.run_once(trigger='manual', force=True)
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'ledger_unavailable')
        self.assertEqual(dispatched, [])

        with patch.object(budget, 'reserve', side_effect=UserError('reserve blocked')):
            res2 = cons.run_once(trigger='manual', force=True)
        self.assertFalse(res2['ok'])
        self.assertEqual(res2['reason'], 'ledger_unavailable')
        self.assertEqual(dispatched, [])

        append = budget._append

        def fail_dispatch(kind, *args, **kwargs):
            if kind == 'dispatch':
                raise OSError('cannot record dispatch')
            return append(kind, *args, **kwargs)

        with patch.object(budget, '_append', side_effect=fail_dispatch):
            result = cons.run_once(force=True)
        self.assertEqual((result['reason'], result['cost_cny']), ('request_not_sent', 0))
        self.assertEqual(cons._load_state()['runs_today'], 0)
        self.assertEqual(cons.status()['budget']['pending_cny'], '0')
        self.assertEqual(dispatched, [])

if __name__ == '__main__':
    unittest.main()
