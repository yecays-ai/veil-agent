"""P6-S1 post-merge hardening (after independent review of PR #452).

Covers the two blockers and the non-blocking diagnostics gaps found after #452 merged:
  1. an embedding-model switch must not re-embed (and pay for) incompatible pending vectors on
     every retry; the explicit reindex restores recovery;
  2. the new structured retrieval/degradation diagnostics reach the API layers P4/P5 read;
  3. the judge's failed request keeps its real candidate count and the shared embedding wait time;
  4. a keyword-only retrieval fallback keeps the vector failure reason in diagnostics.
"""
from test_brain_writer import seed_memory
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_p6_s1_deterministic_fixes import BrainFixture as MemoryFixture, CountingEmbedder
from veil.server.activity_view import live_context, tool_activity_snapshot
from veil.brain.storage import brain_writer
from veil.system import diagnostics
from veil.brain.storage.brain_read import BrainRead
from veil.brain.memory_agent import Memory
from veil.brain.recall.recall_judge import DEFAULTS as JUDGE_DEFAULTS


class FakeJudgeModel:
    def __init__(self, delay=0.0, answer='{"ids": []}'):
        self.delay, self.answer = delay, answer

    def __call__(self, _messages, **_kwargs):
        if self.delay:
            time.sleep(self.delay)
        return (self.answer, 900, 7, 0)


class ModelSwitchRetryTests(MemoryFixture):
    def test_a_model_switch_blocks_paid_retry_until_the_explicit_reindex(self):
        with self.db_conn() as connection:
            created = seed_memory(
                connection, {'body': '第一条记忆'}, embedder=CountingEmbedder([1.0], 'model-a').embed)
            connection.execute("UPDATE memories SET vector_state='pending' WHERE id=?",
                               (created['memory_id'],))
            connection.execute('DELETE FROM vectors')
            connection.commit()
        new_model = CountingEmbedder([1.0], 'model-b')
        blocked = brain_writer.retry_pending_vectors(self.db_conn, new_model.embed)
        self.assertEqual(new_model.calls, 0, 'a model switch must not pay for a rejected embedding')
        self.assertEqual(blocked['blocked'], 'embedding_model_mismatch')
        self.assertEqual(blocked['saved'], 0)
        with self.db_conn() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM vectors').fetchone()[0], 0)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM memories WHERE vector_state='pending'").fetchone()[0], 1)
        # The explicit operator reindex restores the normal pending-vector recovery path.
        with self.db_conn() as connection:
            result = brain_writer.prepare_embedding_reindex(connection, 'model-b')
        self.assertEqual(result['memories_marked_pending'], 1)
        with self.db_conn() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM vectors').fetchone()[0], 0)
        self.assertEqual(brain_writer.retry_pending_vectors(self.db_conn, new_model.embed)['saved'], 1)
        self.assertEqual(new_model.calls, 1)
        with BrainRead(self.db) as reader:
            self.assertEqual(reader.embedding_model(), 'model-b')

    def test_authority_skips_the_retry_before_any_write_after_a_model_switch(self):
        self.memory.call('hold', {'content': '第一段', 'title': '第一段'})
        authority = self.memory.brain_authority
        with self.db_conn() as connection:
            connection.execute("UPDATE memories SET vector_state='pending'")
            connection.commit()
            stored = connection.execute(
                "SELECT value FROM meta WHERE key='embedding_model'").fetchone()
        self.assertIsNotNone(stored)
        authority._last_pending_retry = 0.0
        with patch('veil.brain.storage.brain_writer.retry_pending_vectors',
                   side_effect=AssertionError('must not retry after a model switch')):
            authority._retry_pending(CountingEmbedder([1.0] * 1024, 'another-model').embed)


class DiagnosticsVisibilityTests(MemoryFixture):
    def _judge(self, model, timeout=0.2):
        judge = self.memory.attach_recall_judge(
            self.cfg, model, {**JUDGE_DEFAULTS, 'timeout_seconds': timeout, 'enabled': True})
        judge.make_embedder = lambda: CountingEmbedder([0.4] * 1024, 'fake-embedding')
        return judge

    def test_a_timed_out_judge_keeps_candidates_and_records_the_shared_embedding_wait(self):
        self.memory.call('hold', {'content': '蓝色风筝挂在墙上', 'title': '风筝'})
        self.memory._embedder.calls = 0
        self._judge(FakeJudgeModel(delay=0.9), timeout=0.2)
        self.memory.context('风筝')
        judge = self.memory.last_recall_debug['judge']
        self.assertEqual(judge['status'], 'failed')
        self.assertEqual(judge['reason'], 'timeout')
        self.assertEqual(judge['detail'], 'model')
        self.assertGreater(judge.get('candidates', 0), 0,
                           'a failed judge request must keep the real candidate count')
        self.assertGreater(judge.get('embedding_wait_ms', -1), -1)
        self.assertEqual(self.memory.last_recall_debug['degraded']['stage'], 'judge')

    def test_a_keyword_only_fallback_keeps_the_vector_failure_reason(self):
        self.memory.call('hold', {'content': '蓝色风筝挂在墙上', 'title': '风筝'})

        class BrokenEmbedder:
            model = 'fake-embedding'

            def embed(self, _text):
                raise RuntimeError('embedding down')
        fake = SimpleNamespace(
            retrieval_settings={'backend': 'brain', 'weight_vector': 0.65, 'weight_keyword': 0.35},
            store=SimpleNamespace(root=self.store.root),
            cfg=SimpleNamespace(id='fake', memory={'model': 'fake-embedding',
                                                   'input_cny_per_million': '0'}),
            last_recall_debug={}, embedder=lambda: BrokenEmbedder(), budget=None, _log_failure=Mock(),
            brain_authority=SimpleNamespace(db_path=self.db),
            call=lambda name, args: '')
        rows = Memory.search_candidates(fake, '风筝', 5)
        self.assertEqual(['蓝色风筝挂在墙上'], [row['body'] for row in rows])
        retrieval = fake.last_recall_debug['retrieval']
        self.assertEqual(retrieval.get('degraded'), 'keyword_only')
        self.assertEqual(retrieval.get('fallback'), 'RuntimeError')
        fake._log_failure.assert_called_once()

class ApiPassThroughTests(MemoryFixture):
    def test_live_context_passes_retrieval_and_degraded_to_the_api(self):
        from veil.server.web_agent import Hub
        role = self.store.root / 'peter'
        role.mkdir(parents=True, exist_ok=True)
        context_row = {'time': '2026-11-26T10:00:00+08:00', 'kind': 'chat',
                       'request_id': 'req-456', 'memory_ids': []}
        recall_row = {'time': '2026-11-26T10:00:00+08:00', 'request_id': 'req-456',
                      'retrieval': {'backend': 'brain', 'embedding': 'shared'},
                      'degraded': {'stage': 'judge', 'reason': 'timeout', 'detail': 'model'},
                      'judge': {'status': 'failed', 'candidates': 8}}
        (role / 'context-log.jsonl').write_text(
            json.dumps(context_row, ensure_ascii=False) + '\n', encoding='utf-8')
        (role / 'recall-diagnostics.jsonl').write_text(
            json.dumps(recall_row, ensure_ascii=False) + '\n', encoding='utf-8')

        chain = diagnostics.trace(self.store.root, 'peter', request_id='req-456')
        self.assertEqual(chain['recall']['retrieval']['embedding'], 'shared')
        self.assertEqual(chain['recall']['degraded']['stage'], 'judge')
        self.assertEqual(chain['recall']['judge']['candidates'], 8)
        chat = SimpleNamespace(cfg=SimpleNamespace(id='peter'),
                               store=self.store,
                               short_term_notes=None, voice_style=None, work_checkpoint=None)
        hub = Hub.__new__(Hub)
        hub.chat = chat
        hub._context_log_cache = None
        view = live_context(hub, tool_activity_snapshot(hub), limit=5)
        self.assertEqual(view['turns'][0]['recall']['retrieval']['embedding'], 'shared')
        self.assertEqual(view['turns'][0]['recall']['degraded']['stage'], 'judge')


if __name__ == '__main__':
    unittest.main()
