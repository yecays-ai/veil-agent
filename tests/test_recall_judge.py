"""Ticket 382: the recall relevance judge. Fictional memories, a fake Ombre, a fake judge model and a fake embedder: no network, no paid call.

Covers: it picks from Ombre's hits plus the nearest memories by vector; "none" means no memory and nothing is filled back; hidden,
archived, digested and feel memories never reach it; a timeout, a request error, broken JSON, a letter it was never offered, no embedding
and an exhausted budget all keep ticket 381's recall within the timeout; three failures in a row pause it and it comes back; the switch
off restores 381's recall at once with no model call; nothing written to a memory file; the cost is booked under its own category; wakes
and the short-context path do not use it."""
import json
import re
import sqlite3
import time
import unittest
from concurrent.futures import Future
from decimal import Decimal
from unittest.mock import Mock, patch

from veil.core.agent_types import UserError
from veil.brain.recall.recall_judge import DEFAULTS, JudgeFailed, card_text, parse_choice
from test_recall_rotation import RecallMemoryFixture

QUERY = 'my succulent died again'
VECTORS = {
    'cactus': [0.9, 0.1, 0.0], 'junk': [0.0, 1.0, 0.0], 'quake': [0.2, 0.0, 1.0], 'gone': [0.95, 0.05, 0.0],
    'hidden': [0.93, 0.0, 0.0], 'digested': [0.92, 0.0, 0.0], 'plan': [0.91, 0.0, 0.0], 'second': [0.7, 0.3, 0.1]}
ROWS = {
    'cactus': {'content': 'she kills plants, even cacti, and the mint needs a schedule instead of hope', 'title': 'Kills plants'},
    'junk': {'content': 'again again a long filler talk about the weather and nothing else', 'title': 'Weather filler'},
    'quake': {'content': 'a small earthquake, she said she is fine', 'title': 'Small earthquake'},
    'gone': {'content': 'archived succulent story', 'title': 'Archived plants', 'type': 'archived'},
    'hidden': {'content': 'hidden succulent story', 'title': 'Hidden plants', 'type': 'dynamic'},
    'digested': {'content': 'digested old story about dead leaves', 'title': 'Digested plants'},
    'plan': {'content': 'plan about succulents', 'title': 'A plan', 'type': 'plan'},
    'second': {'content': 'she waters the mint on a schedule now', 'title': 'Mint schedule'},
}


from embedding_fixture import embedding_client


class FakeEmbedder:
    def __init__(self, vector=(1.0, 0.0, 0.0), error=None):
        self.vector, self.error, self.calls = list(vector), error, 0

    def embed(self, text):
        self.calls += 1
        if self.error:
            raise self.error
        return list(self.vector)


class FakeJudgeModel:
    """Answers like the real judge: JSON with the letters of the cards that contain `pick` words. Records every call."""

    def __init__(self, pick=(), delay=0.0, error=None, answer=None, usage=(900, 7, 0)):
        self.pick, self.delay, self.error, self.answer, self.usage = list(pick), delay, error, answer, usage
        self.calls = []

    def __call__(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        if self.answer is not None:
            return (self.answer, *self.usage)
        letters = [line[0] for line in messages[1]['content'].splitlines()
                   if re.match(r'^[A-Z]\) ', line) and any(word in line for word in self.pick)]
        return (json.dumps({'ids': letters}), *self.usage)


def completed_submit(fn, *args):
    # Relevance tests use fake providers; timeout behavior is tested separately.
    result = Future()
    result.set_result(fn(*args))
    return result


class RecallJudgeTests(RecallMemoryFixture, unittest.TestCase):
    def memory(self, rows=ROWS, judge=True, model=None, embedder=None, settings=None, recall=None):
        memory = self.open_memory(rows, vectors=VECTORS, recall=recall or {
            'cooldown_turns': 0, 'association_enabled': False,
        })
        cfg = memory.cfg
        self.model = model if model is not None else FakeJudgeModel(pick=['Kills plants'])
        self.embedder = embedder or FakeEmbedder()
        if judge:
            merged = {**DEFAULTS, 'timeout_seconds': 0.4, **(settings or {})}
            client = embedding_client(cfg, memory.budget, self.embedder.embed)
            memory.embedder = lambda: client
            memory.attach_recall_judge(cfg, self.model, merged)
        return memory

    def recall(self, memory, query=QUERY, **kwargs):
        rows = memory.context(query, include_opening=False, **kwargs)
        return list(memory.last_context_refs), rows[-1]['content'] if rows else ''

    # --- what it chooses ---------------------------------------------------------------------------------------
    def test_unusable_vectors_do_not_send_the_query_to_the_embedding_service(self):
        memory = self.memory()
        with memory.brain_authority._writer() as db, db:
            db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('embedding_model','another-model')")
        self.recall(memory)
        self.assertEqual(self.embedder.calls, 0)
        self.assertTrue(memory.last_recall_debug['retrieval']['model_mismatch'])
        self.assertEqual(memory.last_recall_debug['retrieval']['embedding'], 'skipped')
        self.assertTrue(self.model.calls)

    def test_a_memory_found_only_by_vector_is_recalled_and_the_weak_hit_is_dropped(self):
        memory = self.memory()
        with patch.object(memory.judge._pool, 'submit', side_effect=completed_submit):
            refs, text = self.recall(memory)
        self.assertEqual(['cactus'], refs, memory.judge.last)
        self.assertIn('mint needs a schedule', text)
        self.assertNotIn('weather', text)
        self.assertEqual('ok', memory.judge.last['kind'])
        self.assertEqual('chosen', memory.last_recall_debug['judge']['status'])
        self.assertIn('cactus', memory.last_recall_debug['judge']['picked'])

    def test_regeneration_excludes_replaced_reply_even_from_vector_only_candidates(self):
        memory = self.memory()
        with patch.object(memory.judge._pool, 'submit', side_effect=completed_submit):
            with patch('veil.brain.storage.brain_events.chat_drafts', return_value=[(None, None, 'cactus', 1, None)]):
                with memory.without_chat_drafts({'reply'}):
                    self.recall(memory)
                    self.assertNotIn('Kills plants', str(self.model.calls))
            self.assertIn('cactus', self.recall(memory)[0])

    def test_cards_archived_during_vector_lookup_never_reach_the_judge(self):
        memory = self.memory()
        def archive(*_):
            memory.call('trace_mem', {'bucket_id': 'cactus', 'archive': True})
            return ['cactus']
        with patch.object(memory.judge, 'vector_candidates', side_effect=archive) as lookup, \
                patch.object(memory, 'search_candidates', return_value=[]):
            memory.recall_settings['association_enabled'] = False
            messages = memory.context('plants', include_opening=False)
            self.assertNotIn('cactus', str(messages))
            self.assertEqual(memory.last_context_refs, [])
            lookup.assert_called_once()
        self.assertEqual(self.model.calls, [])
        self.assertEqual(memory.last_recall_debug['judge']['outcome'], 'no_candidates')

    def test_failed_vector_lookup_keeps_direct_and_hidden_diagnostics(self):
        memory = self.memory()
        with patch.object(memory, 'search_candidates', return_value=[{'id': 'junk'}, {'id': 'gone'}]), \
                patch.object(memory.judge.index, 'vector_candidates', side_effect=sqlite3.OperationalError):
            refs, _ = self.recall(memory)
        debug = memory.last_recall_debug
        self.assertEqual(refs, ['junk'])
        self.assertEqual(debug['degraded']['reason'], 'vectors_unreadable')
        self.assertEqual(debug['ombre'], ['junk', 'gone'])
        self.assertEqual(debug['hidden'][0]['id'], 'gone')
        self.assertFalse(self.model.calls)

    def test_judge_reuses_cards_unless_a_concurrent_commit_changes_visibility(self):
        from veil.brain.storage.brain_read import BrainRead
        memory = self.memory()
        with patch.object(BrainRead, 'recall_ownership', autospec=True, side_effect=BrainRead.recall_ownership) as reads:
            self.assertEqual(self.recall(memory)[0], ['cactus'])
            self.assertEqual(reads.call_count, 1)
        choose = memory.judge.choose

        def archive(*args, **kwargs):
            picked = choose(*args, **kwargs)
            memory.call('trace_mem', {'bucket_id': 'cactus', 'archive': True})
            return picked

        with patch.object(memory.judge, 'choose', side_effect=archive):
            refs, text = self.recall(memory)
        self.assertNotIn('cactus', refs)
        self.assertNotIn('Kills plants', text)

    def test_it_may_pick_every_candidate_it_judges_relevant(self):
        """Ticket 419: no hard cap of two; the whole-round budget decides how many fit."""
        memory = self.memory(model=FakeJudgeModel(pick=['Kills plants', 'Mint schedule', 'Small earthquake', 'Weather']),
                             recall={'cooldown_turns': 0, 'association_enabled': False, 'dedup': False})
        with patch.object(memory.judge._pool, 'submit', side_effect=completed_submit):
            refs, _ = self.recall(memory)
        self.assertEqual('chosen', memory.last_recall_debug['judge']['status'])
        self.assertCountEqual(['cactus', 'second', 'quake', 'junk'], refs)

    def test_none_is_an_answer_nothing_is_filled_back_from_ombre(self):
        memory = self.memory(model=FakeJudgeModel(pick=[]))
        refs, text = self.recall(memory)
        self.assertEqual([], refs)
        self.assertEqual('', text.strip())
        self.assertEqual('empty', memory.judge.last['kind'])
        self.assertEqual('empty', memory.last_recall_debug['judge']['status'])
        self.assertEqual([], memory.last_recall_debug['judge']['picked'])
        self.assertEqual(0, memory.judge.failures)

    def test_legacy_hidden_and_digested_reach_the_judge_but_archived_and_plan_do_not(self):
        denied = ('letter', 'feel', 'i')
        rows = {
            **ROWS,
            **{kind: {'title': 'Private ' + kind, 'content': 'succulent died', 'type': kind}
               for kind in denied},
        }
        memory = self.memory(rows=rows)
        hits = memory.search(QUERY)
        self.assertTrue(hits)
        self.assertFalse({hit['id'] for hit in hits} & {*denied, 'plan', 'gone'})
        self.recall(memory)
        sent = self.model.calls[0][0][1]['content']
        for kind in denied:
            self.assertNotIn('Private ' + kind, sent)
        self.assertIn('Hidden plants', sent)
        self.assertIn('Digested plants', sent)
        for banned in ('Archived plants', 'A plan'):
            self.assertNotIn(banned, sent)
        self.assertIn('Kills plants', sent)

    def test_the_judge_reads_only_the_card_and_the_prompt_does_not_ask_him_to_talk_about_the_past(self):
        rows = {**ROWS, 'cactus': {**ROWS['cactus'],
                'content': 'OPENING_DETAIL succulent care. ' + 'A long fictional middle. ' * 15
                           + 'MIDDLE_ONLY_PRIVATE_MARKER ' + 'A long fictional middle. ' * 15
                           + 'CLOSING_DETAIL about cactus soil.'}}
        memory = self.memory(rows=rows)
        self.recall(memory)
        system = self.model.calls[0][0][0]['content']
        user = self.model.calls[0][0][1]['content']
        self.assertNotIn('mention', system.lower())
        self.assertNotIn('remember', system.lower())
        self.assertIn('OPENING_DETAIL', user)
        self.assertIn('[…]', user)
        self.assertIn('CLOSING_DETAIL', user)  # both ends survive the card budget
        self.assertNotIn('MIDDLE_ONLY_PRIVATE_MARKER', user)
        self.assertEqual({'json_output': True, 'max_tokens': 200, 'thinking': 'prefer_disabled', 'request_timeout': 0.4},
                         {key: value for key, value in self.model.calls[0][1].items()})

    def test_an_immediate_follow_up_is_judged_again(self):
        memory = self.memory(recall={'cooldown_turns': 3, 'association_enabled': False})
        self.assertEqual(['cactus'], self.recall(memory)[0])
        self.model.answer = '{"ids": []}'
        self.assertEqual([], self.recall(memory, '那我当时是什么反应？')[0])
        self.model.answer = None
        self.assertEqual(['cactus'], self.recall(memory)[0])

    # --- failures keep ticket 381's recall, quickly ---------------------------------------------------------------
    def assert_falls_back(self, memory, reason, limit=1.5, expected=('hidden', 'digested', 'cactus', 'second', 'junk', 'quake')):
        started = time.monotonic()
        refs, _ = self.recall(memory)
        self.assertLess(time.monotonic() - started, limit)
        self.assertEqual(list(expected), refs)
        self.assertEqual('failed', memory.judge.last['kind'])
        self.assertEqual(reason, memory.judge.last['reason'])

    def test_failed_judge_keeps_todays_recall_within_the_timeout(self):
        from openai import APITimeoutError

        for reason, provider in (
            ('timeout', {'model': FakeJudgeModel(delay=2.0)}),
            ('timeout', {'model': FakeJudgeModel(error=APITimeoutError(request=Mock()))}),
            ('request_error', {'model': FakeJudgeModel(error=ConnectionError('network is down'))}),
            ('bad_json', {'model': FakeJudgeModel(answer='sure! {"ids": [')}),
            ('embedding_error', {'embedder': FakeEmbedder(error=ConnectionError('no route'))}),
        ):
            with self.subTest(reason=reason):
                expected = ('hidden', 'junk') if reason == 'embedding_error' else ('hidden', 'digested', 'cactus', 'second', 'junk', 'quake')
                self.assert_falls_back(self.memory(**provider), reason, limit=1.2, expected=expected)

    def test_an_exhausted_budget_keeps_todays_recall_and_sends_nothing(self):
        memory = self.memory()
        real_estimate = memory.budget.estimate

        def refuse_the_judge_only(character, model, tokens, rate):
            if tokens == max(512, len(QUERY.encode('utf-8'))):       # the judge's own embedding request, not Ombre's
                raise UserError('向量请求超过共享预算，未发送。')
            return real_estimate(character, model, tokens, rate)
        memory.budget.estimate = refuse_the_judge_only
        self.assert_falls_back(memory, 'embedding_error', expected=('hidden', 'junk'))
        self.assertEqual([], self.model.calls)

    def test_the_judge_s_embedding_request_is_booked_like_other_vector_requests(self):
        def estimates(memory):
            self.recall(memory)
            return sum(event['type'] == 'reserve' and event.get('accounting') == 'embedding-estimate'
                       for event in self.store.read('costs.jsonl'))
        off = estimates(self.memory(judge=False))
        self.setUp()
        on = estimates(self.memory())
        self.assertEqual(off + 1, on)

    def test_a_refused_model_budget_keeps_todays_recall(self):
        memory = self.memory()
        real_reserve = memory.budget.reserve

        def refuse(cfg, **kwargs):
            if kwargs.get('category') == 'recall_judge':
                raise UserError('本次费用上限会超过，未发送。')
            return real_reserve(cfg, **kwargs)
        memory.budget.reserve = refuse
        self.assert_falls_back(memory, 'request_error')
        self.assertEqual([], self.model.calls)

    def test_paused_judge_keeps_a_short_embedding_timeout_and_keyword_fallback(self):
        memory = self.memory()
        memory.judge.open_until = memory.judge.clock() + 60
        embedder = embedding_client(memory.cfg, memory.budget, self.embedder.embed)
        memory.embedder = lambda: embedder
        client = Mock()
        client.embeddings.create.side_effect = TimeoutError
        embedder._ensure_client = lambda: client
        self.assertEqual(self.recall(memory)[0], ['hidden', 'junk'])
        self.assertEqual(client.embeddings.create.call_args.kwargs['timeout'], 0.4)
        self.assertEqual(embedder.timeout, 20)
        self.assertEqual(memory.last_recall_debug['retrieval']['degraded'], 'keyword_only')
        self.assertEqual(self.model.calls, [])

    def test_outage_keeps_all_direct_hits_and_pins(self):
        rows = {f'card{i}': {'content': f'Garden roses in row {i}', 'title': f'Bed {i}'} for i in range(8)}
        rows['card7']['pinned'] = True
        memory = self.memory(rows, model=FakeJudgeModel(error=TimeoutError()), settings={'breaker_failures': 1})
        for status in ('failed', 'skipped'):
            refs, _ = self.recall(memory, 'garden roses')
            debug = memory.last_recall_debug
            self.assertEqual(debug['judge']['status'], status)
            self.assertEqual(refs, debug['ombre'])
        self.assertEqual(len(self.model.calls), 1)

    def test_three_failures_in_a_row_pause_the_judge_and_it_comes_back_later(self):
        memory = self.memory(model=FakeJudgeModel(error=ConnectionError('down')), settings={'breaker_failures': 3, 'breaker_seconds': 60})
        now = [1000.0]
        memory.judge.clock = lambda: now[0]
        for _ in range(3):
            refs = self.recall(memory)[0]
            self.assertEqual(['hidden', 'digested', 'cactus', 'second', 'junk', 'quake'], refs)
        self.assertEqual(3, len(self.model.calls))
        self.assertTrue(memory.judge.breaker_open())
        self.assertEqual(memory.set_association_enabled(True)['effective_mode'], 'disabled')
        with patch.object(memory.judge, '_request', wraps=memory.judge._request) as request:
            refs = self.recall(memory)[0]
            request.assert_not_called()
        self.assertEqual(['hidden', 'digested', 'cactus', 'second', 'junk', 'quake'], refs)
        self.assertEqual(memory.last_recall_debug['judge']['reason'], 'breaker_open')
        self.assertEqual(3, len(self.model.calls))
        now[0] += 61
        self.model.error = None
        self.model.pick = ['Kills plants']
        self.assertEqual(['cactus'], self.recall(memory)[0])
        self.assertEqual(0, memory.judge.failures)

    # --- the switch ----------------------------------------------------------------------------------------------
    def test_switch_off_keeps_hybrid_retrieval_without_any_judge_request(self):
        memory = self.memory()
        self.assertEqual(['cactus'], self.recall(memory)[0])
        embeds, calls = self.embedder.calls, len(self.model.calls)
        memory.judge.set_enabled(False)
        self.assertEqual(['hidden', 'digested', 'cactus', 'second', 'junk', 'quake'], self.recall(memory)[0])
        self.assertEqual((embeds + 1, calls), (self.embedder.calls, len(self.model.calls)))
        self.assertFalse(memory.judge.status()['enabled'])
        self.assertEqual(memory.set_association_enabled(True)['effective_mode'], 'main_model')
        memory.judge.set_enabled(True)
        self.assertEqual(memory.association_status()['effective_mode'], 'judge')
        memory.set_association_enabled(False)
        self.assertEqual(['cactus'], self.recall(memory)[0])

    def test_the_switch_survives_a_restart_and_the_table_can_turn_it_off_by_default(self):
        memory = self.memory()
        memory.judge.set_enabled(False)
        self.assertFalse(self.memory().judge.enabled())
        memory.judge.set_enabled(True)
        self.assertTrue(self.memory().judge.enabled())
        off = self.memory(settings={'enabled': False})
        (self.store.root / 'fake' / 'recall-judge.json').unlink()
        self.assertFalse(off.judge.enabled())

    def test_the_judge_never_writes_a_memory_row(self):
        memory = self.memory()
        def snapshot():
            conn = sqlite3.connect(str(memory.brain_authority.db_path))
            try:
                return conn.execute('SELECT id, title, body FROM memories ORDER BY id').fetchall()
            finally:
                conn.close()
        before = snapshot()
        self.recall(memory)
        memory.judge.set_enabled(False)
        self.recall(memory)
        self.assertEqual(before, snapshot())

    # --- cost, scope, helpers --------------------------------------------------------------------------------------
    def test_the_cost_is_booked_under_its_own_category(self):
        memory = self.memory()
        self.recall(memory)
        events = [json.loads(line) for line in (self.store.root / 'costs.jsonl').read_text(encoding='utf-8').splitlines()]
        reserve = [event for event in events if event['type'] == 'reserve' and event.get('category') == 'recall_judge']
        self.assertEqual(1, len(reserve))
        settle = [event for event in events if event['type'] == 'settle' and event['id'] == reserve[0]['id']]
        self.assertEqual('recall-judge', reserve[0]['accounting'])
        self.assertEqual(1, len(settle))
        self.assertGreater(Decimal(settle[0]['amount']), 0)
        self.assertGreater(Decimal(memory.judge.status()['spent_today']), 0)

    # --- the real chat turn already holds the model-settings locks (CodeRabbit, PR 382) -----------------------------
    def test_the_judge_uses_the_lock_free_request_function_while_the_chat_turn_holds_the_model_locks(self):
        import threading
        lock = threading.Lock()
        fake = FakeJudgeModel(pick=['Kills plants'])
        seen = []

        def locked_call(messages, **kwargs):
            # Fail deterministically if the locking wrapper is called while chat owns the lock.
            if not lock.acquire(blocking=False):
                raise AssertionError('recall waited for the chat settings lock')
            try:
                return fake(messages, **kwargs)
            finally:
                lock.release()

        def raw(messages, **kwargs):
            seen.append(kwargs.get('_provider'))
            return fake(messages, **{key: value for key, value in kwargs.items() if key != '_provider'})
        locked_call.raw = raw
        memory = self.memory(model=locked_call)
        with lock:                           # the chat turn holds them for its whole length
            refs, _ = self.recall(memory)
        self.assertEqual(['cactus'], refs)
        self.assertEqual(1, len(seen))
        self.assertEqual('fake', seen[0]['model'])   # a snapshot of the background provider

    def test_the_request_is_marked_as_dispatched_before_it_is_sent(self):
        memory = self.memory()
        self.recall(memory)
        events = [json.loads(line) for line in (self.store.root / 'costs.jsonl').read_text(encoding='utf-8').splitlines()]
        reserve = next(event for event in events if event['type'] == 'reserve' and event.get('category') == 'recall_judge')
        self.assertIn({'type': 'dispatch', 'id': reserve['id']}, [{'type': e['type'], 'id': e.get('id')} for e in events])

    def test_the_judge_decides_over_the_expanded_association_pool(self):
        rows = {key: ROWS[key] for key in ('cactus', 'junk', 'quake', 'second')}
        rows['wander'] = {'content': 'an old wandering memory about our first rainy evening outside',
                          'title': 'Wander', 'importance': 9}
        recall = {'cooldown_turns': 0}
        empty = self.memory(rows, model=FakeJudgeModel(pick=[]), recall=recall)
        refs, text = self.recall(empty)
        self.assertEqual([], refs)
        self.assertEqual('empty', empty.last_recall_debug['judge'].get('status'))  # judge answered: nothing fits
        self.assertEqual([], empty.last_recall_debug['relevant_recall'])
        self.setUp()
        picked = self.memory(rows, recall=recall)
        refs, text = self.recall(picked)
        self.assertEqual('cactus', refs[0])                    # the judged memory still comes first
        self.assertEqual(1, refs.count('cactus'))              # and is not injected twice
        self.assertEqual(['cactus'], picked.last_recall_debug['relevant_recall'])
        self.setUp()
        failed = self.memory(rows, model=FakeJudgeModel(error=ConnectionError('down')), recall=recall)
        refs, _ = self.recall(failed)
        self.assertIn('junk', refs)  # local query hits survive the failure
        self.assertNotIn('wander', refs)  # unjudged associations do not

    def test_judged_opening_keeps_pins_without_reintroducing_unrelated_memories(self):
        memory = self.memory(model=FakeJudgeModel(pick=[]))
        memory.opening = [{'id': 'junk', 'title': '', 'body': 'Unrelated weather talk'}]
        memory.context('hi')
        self.assertNotIn('junk', memory.last_context_refs)
        self.assertEqual('empty', memory.last_recall_debug['judge']['status'])
        memory.opening = [{'id': 'junk', 'title': '核心准则', 'body': 'A user pin'}]
        memory.context('hi')
        self.assertNotIn('junk', memory.last_context_refs)
        memory.brain_authority.call('trace_mem', {'bucket_id': 'junk', 'pinned': True})
        memory.context('hi')
        self.assertIn('junk', memory.last_context_refs)

    def test_a_timed_out_shared_embedding_does_not_block_a_second_time(self):
        memory = self.memory()
        memory.retrieval_settings['backend'] = 'brain'
        (self.store.root / 'fake' / 'brain.db').touch()
        future = Mock()
        future.result.side_effect = TimeoutError
        memory.judge._refresh_index = lambda: True
        memory.judge._pool.submit = lambda fn, query: future
        refs, _ = self.recall(memory)
        waits = [call.kwargs['timeout'] for call in future.result.call_args_list]
        self.assertEqual([1.4], waits)
        self.assertEqual('TimeoutError', memory.last_recall_debug['retrieval']['embedding_failure'])
        self.assertIn('junk', refs)
        self.assertEqual(self.model.calls, [])

    def test_cold_event_cannot_reenter_by_vector_on_chat_or_wake(self):
        memory = self.memory()
        from test_native_memory import fixture_event_append
        fixture_event_append(memory, 'events', {'event_id': 'cold-cactus', 'memory_id': 'cactus',
                                                'status': 'closed', 'closed_reason': 'finished'})
        for wake in (False, True):
            refs, _ = self.recall(memory, wake=wake)
            self.assertNotIn('cactus', memory.last_recall_debug['judge']['vector'])
            self.assertNotIn('cactus', refs)
        self.assertIn('mint needs a schedule', memory._brain_read(lambda r: r.raw('cactus')))

    def test_direct_search_skips_but_short_chat_still_uses_the_judge(self):
        memory = self.memory(recall={'cooldown_turns': 0, 'association_enabled': False})
        memory.context('', include_opening=False, direct_only=True)
        self.assertEqual([], self.model.calls)
        memory.assisted_settings = lambda query, recent: {'threshold': 0.99, 'rounds': 2}
        memory.context('ok', include_opening=False, recent=[{'role': 'user', 'content': 'x'}])
        self.assertEqual(1, len(self.model.calls))

    def test_parse_choice_and_card_text(self):
        letters = {'A': 'one', 'B': 'two', 'C': 'three'}
        self.assertEqual([], parse_choice('{"ids": []}', letters))
        self.assertEqual(['two', 'one', 'three'], parse_choice('{"ids": ["B", "A", "C"]}', letters))
        self.assertEqual(['one'], parse_choice('{"ids": ["A", "A"]}', letters))
        for bad in ('', 'null', '[]', '{"ids": null}', '{"ids": [1]}', '{"ids": ["Q"]}', None):
            with self.assertRaises(JudgeFailed):
                parse_choice(bad, letters)
        row = {'title': 'A title', 'body': 'body\n\n关键词：甲、乙', 'tags_json': '["one", "two words"]'}
        self.assertEqual('A title | body 关键词：甲、乙 | one two words', card_text(row))
        self.assertEqual('Old name | body | self',
                         card_text({'name': 'Old name', 'body': 'body', 'tags_json': '["self"]'}))

    def test_labels_stay_parseable_past_twenty_six_candidates(self):
        from veil.brain.recall.recall_judge import labels_for
        labels = labels_for(32)
        self.assertEqual(32, len(set(labels)))
        self.assertEqual('A', labels[0])
        self.assertEqual('Z', labels[25])
        self.assertTrue(all(label.isalnum() for label in labels))
        letters = {label: f'm{index}' for index, label in enumerate(labels)}
        self.assertEqual(['m26', 'm27'], parse_choice('{"ids": ["A2", "B2"]}', letters))




    def test_diagnostic_append_failure_does_not_fail_successful_judge_choice(self):
        memory = self.memory()
        real_append = memory.store.append
        def fail_diag(path, row):
            if path == memory.diagnostics:
                raise OSError('disk full')
            return real_append(path, row)
        memory.store.append = fail_diag
        refs, _ = self.recall(memory)
        self.assertEqual(['cactus'], refs)
        self.assertEqual('chosen', memory.last_recall_debug['judge']['status'])

    def test_prepare_logs_index_refresh_failure_without_leaking_query(self):
        memory = self.memory()
        broken_index = Mock()
        broken_index.refresh.side_effect = OSError('secret-db-path-123')
        memory.judge.index = broken_index
        try:
            with self.assertLogs('veil.brain.recall.recall_judge', level='WARNING') as captured:
                self.assertEqual(memory.judge.prepare('my private diary query')[0], ())
        finally:
            memory.judge.close()
        joined = '\n'.join(captured.output)
        self.assertIn('Recall index refresh failed (OSError)', joined)
        self.assertNotIn('secret-db-path-123', joined)
        self.assertNotIn('my private diary query', joined)

if __name__ == '__main__':
    unittest.main()
