"""B2: one requirement failure belongs to one budget identity; local failures prove themselves.

G1 S1: a frozen/local preflight rejection is a proven no-op and must not pause autonomy.
G1 S2: a local save that never calls the vector service books no vector cost, and a tight money
        limit must not block the local body save.
G1 S3: an image-input fallback dispatches twice, so each dispatch needs its own reservation.
"""
import base64
import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.brain.memory_agent import Memory
from veil.brain.storage import brain_authority, brain_writer, veil_brain
from veil.core.agent_types import RequestNotSent
from veil.core.veil_agent import (ActivityState, Budget, Chat, Character, Store,
                                  load_character)
from veil.life.lab_preview import LabPreviewResult
from veil.system.runtime_monitor import RuntimeMonitor


class FakeEmbedder:
    """Local stand-in for the paid embeddings provider; records reported usage."""

    def __init__(self, tokens):
        self.usage_tokens = None
        self._tokens = tokens
        self.calls = []

    def embed(self, text):
        self.calls.append(text)
        self.usage_tokens = self._tokens
        return [0.1] * 8


def create_brain(store, role='fake'):
    database = store.root / role / 'brain.db'
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(database))
    connection.executescript(veil_brain.SCHEMA)
    brain_writer.ensure_schema(connection)
    connection.close()
    return database


def memory_character(root):
    provider = {'model': 'fake', 'max_input_tokens': 20000,
                'input_cny_per_million': '1', 'cached_input_cny_per_million': '1',
                'output_cny_per_million': '2'}
    memory = {'model': 'fake-embedding', 'input_cny_per_million': '1',
              'base_url': 'https://example.invalid/v1',
              'brain': {'write_authority': True, 'shadow': False}}
    cfg = Character('fake', 'Example', 'persona', 20, 1024, provider, 'fake', memory)
    cfg.root = str(root)
    return cfg


class MemoryFailureClassificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'data')
        self.cfg = memory_character(self.root)
        create_brain(self.store)
        self.budget = Budget(self.store)
        self.activity = ActivityState(self.store.root / 'fake' / 'resident-state.json')
        self.activity.set(True)
        self.monitor = RuntimeMonitor(self.store, 'fake', self.activity)
        self.memory = Memory(self.cfg, self.store, self.budget, Mock(),
                             runtime_monitor=self.monitor)
        self.addCleanup(self.memory.__exit__, None, None, None)

    def test_frozen_brain_rejects_before_any_write(self):
        brain_authority.freeze(self.store, 'fake')
        self.addCleanup(brain_authority.unfreeze, self.store, 'fake')
        authority = self.memory.brain_authority
        original_write = authority._write
        authority._write = Mock(wraps=original_write)
        self.addCleanup(setattr, authority, '_write', original_write)
        with self.assertRaises(brain_authority.LocalWriteNotSent):
            authority.call('hold', {'content': 'frozen body', 'title': 'Frozen'})
        authority._write.assert_not_called()
        connection = sqlite3.connect(str(authority.db_path))
        try:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM memories').fetchone()[0], 0)
        finally:
            connection.close()
        self.assertTrue(self.activity.enabled())
        brain_authority.unfreeze(self.store, 'fake')
        text = self.memory.call('hold', {'content': 'after thaw', 'title': 'Thawed'})
        self.assertTrue(text.startswith('新建→'))
        self.assertTrue(self.activity.enabled())

    def test_local_rejection_is_not_sent_and_keeps_autonomy(self):
        args = {'content': 'rejected body', 'title': 'Rejected'}
        operation, duplicate = self.memory.begin_write(args)
        self.assertIsNone(duplicate)
        original = self.memory.brain_authority.call
        self.memory.brain_authority.call = Mock(
            side_effect=brain_authority.LocalWriteNotSent('memory writes are frozen for cutover'))
        self.addCleanup(setattr, self.memory.brain_authority, 'call', original)
        with self.assertRaises(brain_authority.LocalWriteNotSent):
            self.memory.call('hold', args, write_operation=operation)
        self.assertTrue(self.activity.enabled())
        status = self.monitor.snapshot()
        self.assertEqual((status['module'], status['classification'], status['code']),
                         ('memory', 'safe_to_retry', 'memory_operation_not_sent'))
        self.assertEqual(self.memory.pending_writes, [])
        journal = self.store.read('fake/memory/_agent/write-reconciliation.jsonl')
        self.assertEqual([row['status'] for row in journal[-2:]],
                         ['submitted', 'not_submitted'])
        self.memory.brain_authority.call = original
        text = self.memory.call('hold', {'content': 'after thaw', 'title': 'Thawed'})
        self.assertTrue(text.startswith('新建→'))

    def test_unknown_remote_failure_keeps_no_replay_and_pauses(self):
        args = {'content': 'lost reply body', 'title': 'Lost'}
        operation, _ = self.memory.begin_write(args)
        original = self.memory.brain_authority.call
        self.memory.brain_authority.call = Mock(side_effect=RuntimeError('timeout after send'))
        self.addCleanup(setattr, self.memory.brain_authority, 'call', original)
        with self.assertRaises(RuntimeError):
            self.memory.call('hold', args, write_operation=operation)
        self.assertFalse(self.activity.enabled())
        self.assertEqual(self.monitor.snapshot()['classification'], 'unknown')
        self.assertEqual([row['operation_id'] for row in self.memory.pending_writes],
                         [operation])

    def test_failed_transaction_leaves_no_write_and_does_not_pause(self):
        args = {'content': 'transaction rolls back', 'title': 'Rolled back'}
        operation, _ = self.memory.begin_write(args)
        with patch.object(brain_writer, 'apply_digest', side_effect=sqlite3.OperationalError('write failed')):
            with self.assertRaises(sqlite3.OperationalError):
                self.memory.call('hold', args, write_operation=operation)
        self.assertFalse(brain_writer.committed_write_claim(self.memory.brain_authority.db_path, operation))
        self.assertEqual(self.memory.pending_writes, [])
        self.assertTrue(self.activity.enabled())

    def test_failed_rollback_has_no_proof_of_no_write(self):
        connection = Mock(in_transaction=True)
        connection.rollback.side_effect = sqlite3.OperationalError('rollback failed')
        error = sqlite3.OperationalError('write failed')
        brain_writer._rolled_back(connection, error)
        self.assertFalse(getattr(error, 'not_sent', False))

    def test_committed_claim_is_verified_by_the_local_write_journal(self):
        args = {'content': 'provable body', 'title': 'Provable'}
        operation, _ = self.memory.begin_write(args)
        connection = sqlite3.connect(str(self.memory.brain_authority.db_path))
        try:
            other = {'body': args['content'], 'title': 'Another operation'}
            brain_writer.create_memory(connection, other, operation_id='unrelated')
            self.assertFalse(brain_writer.committed_write_claim(
                self.memory.brain_authority.db_path, operation))
            self.memory.brain_authority.call('hold', args, operation_id=operation)
            self.monitor.observe_memory({'code': 'memory_operation_failed', 'tool': 'hold',
                                         'error_code': 'unknown', 'operation_id': operation})
        finally:
            connection.close()
        self.memory.__exit__(None, None, None)
        reopened = Memory(self.cfg, self.store, self.budget, Mock(),
                          runtime_monitor=self.monitor)
        self.addCleanup(reopened.__exit__, None, None, None)
        self.assertEqual(reopened.pending_writes, [])
        journal = self.store.read('fake/memory/_agent/write-reconciliation.jsonl')
        self.assertEqual([row['status'] for row in journal[-2:]], ['submitted', 'confirmed'])
        status = self.monitor.snapshot()
        self.assertEqual((status['classification'], status['code']),
                         ('safe_recovery', 'memory_operation_verified'))

    def test_verified_event_clears_only_the_unknown_write_state(self):
        self.monitor.observe_memory({'code': 'memory_operation_failed', 'tool': 'hold',
                                     'error_code': 'unknown', 'operation_id': 'original'})
        self.assertFalse(self.activity.enabled())
        self.monitor.observe_memory({'code': 'retry_succeeded', 'stage': 'mcp_verified',
                                     'tool': 'hold'})
        self.assertEqual(self.monitor.snapshot()['classification'], 'unknown')
        self.monitor.observe_memory({'code': 'memory_operation_verified', 'operation_id': 'other'})
        self.assertEqual(self.monitor.snapshot()['classification'], 'unknown')
        self.monitor.observe_memory({'code': 'memory_operation_verified', 'operation_id': 'original'})
        status = self.monitor.snapshot()
        self.assertEqual((status['classification'], status['code']),
                         ('safe_recovery', 'memory_operation_verified'))

    def test_local_save_without_an_embedder_books_no_vector_cost(self):
        self.budget.daily = Decimal('0.00001')  # an old vector preflight would refuse the save
        text = self.memory.call('hold', {'content': 'local only body', 'title': 'Local'})
        self.assertTrue(text.startswith('新建→'))
        rows = self.store.read('costs.jsonl')
        self.assertFalse([row for row in rows
                          if str(row.get('accounting', '')).startswith('embedding')])
        self.assertEqual(self.budget.totals()[2], 0)
        connection = sqlite3.connect(str(self.memory.brain_authority.db_path))
        try:
            state = connection.execute('SELECT vector_state FROM memories').fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(state, 'pending')

    def test_actual_embedding_usage_is_settled_and_reported(self):
        self.memory._embedder = FakeEmbedder(1000)
        text = self.memory.call('hold', {'content': 'used vector body', 'title': 'Used'})
        self.assertTrue(text.startswith('新建→'))
        rows = self.store.read('costs.jsonl')
        reserve = next(row for row in rows if row['type'] == 'reserve')
        settle = next(row for row in rows
                      if row['type'] == 'settle' and row['id'] == reserve['id'])
        self.assertEqual(settle['accounting'], 'embedding-usage')
        self.assertEqual(Decimal(settle['amount']), Decimal('0.001'))
        self.assertEqual(settle['usage_tokens'], 1000)
        self.assertEqual(Decimal(settle['released_amount']),
                         Decimal(reserve['amount']) - Decimal('0.001'))
        self.assertEqual(self.budget.totals()[2], 0)

    def test_pending_vector_retry_records_its_actual_cost(self):
        connection = sqlite3.connect(str(self.memory.brain_authority.db_path))
        try:
            pending = brain_writer.create_memory(connection, {'body': 'pending old body'},
                                                 embedder=None)
        finally:
            connection.close()
        self.assertEqual(pending['vector_state'], 'pending')
        embedder = FakeEmbedder(700)
        self.memory._embedder = embedder
        self.memory.call('hold', {'content': 'new body', 'title': 'New'})
        self.assertEqual(embedder.calls, ['new body', 'pending old body'])
        rows = self.store.read('costs.jsonl')
        reserve = next(row for row in rows if row['type'] == 'reserve')
        settle = next(row for row in rows
                      if row['type'] == 'settle' and row['id'] == reserve['id'])
        self.assertEqual(Decimal(settle['amount']), Decimal('0.0014'))
        self.assertEqual(settle['usage_tokens'], 1400)
        connection = sqlite3.connect(str(self.memory.brain_authority.db_path))
        try:
            states = {row[0] for row in connection.execute('SELECT vector_state FROM memories')}
        finally:
            connection.close()
        self.assertEqual(states, {'ready'})


    def test_pending_vector_retry_stops_before_going_past_its_reservation(self):
        connection = sqlite3.connect(str(self.memory.brain_authority.db_path))
        try:
            for i in range(15):
                brain_writer.create_memory(connection, {'body': f'pending body {i}'})
        finally:
            connection.close()
        embedder = FakeEmbedder(8192)
        self.memory._embedder = embedder
        self.memory.call('hold', {'content': 'one new memory'})
        self.assertEqual(len(embedder.calls), 12)
        rows = self.store.read('costs.jsonl')
        reserve, settle = rows
        self.assertEqual(settle['usage_tokens'], 12 * 8192)
        self.assertEqual(Decimal(settle['amount']), Decimal(reserve['amount']))
        connection = sqlite3.connect(str(self.memory.brain_authority.db_path))
        try:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM memories WHERE vector_state='pending'").fetchone()[0], 4)
        finally:
            connection.close()

    def test_embedding_preflight_rejection_is_not_charged(self):
        self.memory._embedder = SimpleNamespace(
            embed=Mock(side_effect=RequestNotSent('no request was sent')))
        self.assertTrue(self.memory.call('hold', {'content': 'still saved'}).startswith('新建→'))
        settlements = [row for row in self.store.read('costs.jsonl') if row['type'] == 'settle']
        self.assertEqual(len(settlements), 1)
        self.assertEqual(Decimal(settlements[0]['amount']), Decimal(0))

    def test_tight_vector_budget_still_saves_the_body_locally(self):
        self.memory._embedder = FakeEmbedder(1000)
        self.budget.daily = Decimal('0.00001')
        text = self.memory.call('hold', {'content': 'body without index budget',
                                         'title': 'Broke'})
        self.assertTrue(text.startswith('新建→'))
        rows = self.store.read('costs.jsonl')
        self.assertFalse([row for row in rows
                          if str(row.get('accounting', '')).startswith('embedding')])
        connection = sqlite3.connect(str(self.memory.brain_authority.db_path))
        try:
            state = connection.execute('SELECT vector_state FROM memories').fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(state, 'pending')
        self.assertEqual(self.budget.totals()[2], 0)

    def test_sent_embedding_with_unknown_usage_keeps_conservative_charge(self):
        class BrokenEmbedder:
            usage_tokens = None

            def embed(self, text):
                raise RuntimeError('connection lost after send')

        args = {'content': 'sent but unconfirmed body', 'title': 'Unknown'}
        self.memory._embedder = BrokenEmbedder()
        normal_tokens = max(8192, len(json.dumps(args, ensure_ascii=False).encode('utf-8')) + 2048)
        text = self.memory.call('hold', args)
        self.assertIn('检索索引待重试', text)
        rows = self.store.read('costs.jsonl')
        reserve = next(row for row in rows if row['type'] == 'reserve')
        settle = next(row for row in rows
                      if row['type'] == 'settle' and row['id'] == reserve['id'])
        self.assertEqual(settle['accounting'], 'embedding-estimate')
        # The first save attempt and the pending-vector retry both left the machine.
        self.assertEqual(Decimal(settle['amount']),
                         2 * Decimal(normal_tokens) / Decimal(1_000_000))
        self.assertEqual(self.budget.totals()[2], 0)


class ImageFallbackBudgetIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Fictional persona', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text('''name = "Test"
provider = "fake"
persona = "persona/test.md"
history_rounds = 20
max_output_tokens = 80
[providers.fake]
model = "fake-vision-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
''', encoding='utf-8')
        self.cfg = load_character(self.root, 'test')
        self.store = Store(self.root / 'data')
        self.image_uri = ('data:image/jpeg;base64,'
                          + base64.b64encode(b'transient preview').decode('ascii'))

    def costs(self):
        return self.store.read('costs.jsonl')

    def dispatched_ids(self):
        return [row['id'] for row in self.costs() if row['type'] == 'dispatch']

    def settlement(self, request_id):
        return next(row for row in self.costs()
                    if row['type'] == 'settle' and row['id'] == request_id)

    def reservation(self, request_id):
        return next(row for row in self.costs()
                    if row['type'] == 'reserve' and row['id'] == request_id)

    def test_tool_loop_image_fallback_uses_a_new_reservation_per_dispatch(self):
        cfg = replace(self.cfg, tools={'enabled': True, 'folder': 'data/test/workspace',
                                       'max_steps': 3, 'max_result_bytes': 8192})
        call = SimpleNamespace(id='preview-call', function=SimpleNamespace(
            name='preview_lab_page', arguments=json.dumps({'path': 'lab/game.html'})))
        first = SimpleNamespace(content=None, tool_calls=[call],
                                model_dump=lambda exclude_none=True: {
                                    'role': 'assistant', 'content': None, 'tool_calls': [{
                                        'id': 'preview-call', 'type': 'function', 'function': {
                                            'name': 'preview_lab_page',
                                            'arguments': call.function.arguments}}]})
        final = SimpleNamespace(content='I can see the rendered Lab page.', tool_calls=[],
                                model_dump=lambda exclude_none=True: {
                                    'role': 'assistant',
                                    'content': 'I can see the rendered Lab page.'})
        requests = []
        image_uri = self.image_uri

        class Tools:
            tools = [SimpleNamespace(name='preview_lab_page', description='preview',
                                     inputSchema={'type': 'object',
                                                  'properties': {'path': {'type': 'string'}},
                                                  'required': ['path'],
                                                  'additionalProperties': False})]
            capability_event = None
            capability_event_model = None

            def begin_request(self):
                return None

            def preview_summary(self, name, args):
                return args.get('path', name)

            def invoke(self, name, args, approval, *, should_stop=None):
                return (LabPreviewResult('Page loaded: yes. Screenshot captured: yes.',
                                         image_uri), '成功', args['path'])

        class VisionRejected(Exception):
            status_code = 400
            message = 'This model does not support image input.'

        def model(messages, **kwargs):
            requests.append([dict(message) for message in messages])
            if len(requests) == 2:
                raise VisionRejected()
            return (first if len(requests) == 1 else final), 100, 20, 0, 'stop'

        chat = Chat(cfg, self.store, Budget(self.store), Mock(side_effect=model),
                    tools=Tools(), output=lambda _: None)
        reply = chat.send('Preview my Lab page.')
        self.assertEqual(reply, 'I can see the rendered Lab page.')
        self.assertEqual(len(requests), 3)
        self.assertIn('image_url', json.dumps(requests[1]))
        self.assertNotIn('image_url', json.dumps(requests[2]))
        dispatched = self.dispatched_ids()
        self.assertEqual(len(dispatched), 3)
        self.assertEqual(len(set(dispatched)), 3)
        rejected, retried = dispatched[1], dispatched[2]
        self.assertNotEqual(rejected, retried)
        rejected_settle = self.settlement(rejected)
        self.assertEqual(Decimal(rejected_settle['amount']),
                         Decimal(self.reservation(rejected)['amount']))
        self.assertNotEqual(rejected_settle['accounting'], 'request-not-sent')
        retried_settle = self.settlement(retried)
        self.assertGreater(Decimal(retried_settle['amount']), Decimal(0))
        self.assertLessEqual(Decimal(retried_settle['amount']),
                             Decimal(self.reservation(retried)['amount']))
        self.assertEqual(chat.budget.totals()[2], 0)

    def test_text_image_fallback_uses_a_new_reservation_per_dispatch(self):
        cfg = replace(self.cfg, tools={})
        requests = []

        class VisionRejected(Exception):
            status_code = 400
            message = 'This model does not support image input.'

        def model(messages, **kwargs):
            requests.append([dict(message) for message in messages])
            if len(requests) == 1:
                raise VisionRejected()
            return ('Fictional reply after seeing no image', 100, 20, 0)

        chat = Chat(cfg, self.store, Budget(self.store), Mock(side_effect=model),
                    output=lambda _: None)
        reply = chat.send('What is in this screenshot?', transient_images=[self.image_uri])
        self.assertEqual(reply, 'Fictional reply after seeing no image')
        self.assertTrue(chat.last_transient_image_rejected)
        self.assertEqual(len(requests), 2)
        self.assertIn('image_url', json.dumps(requests[0]))
        self.assertFalse(any(part.get('type') == 'image_url'
                             for message in requests[1]
                             if isinstance(message.get('content'), list)
                             for part in message['content']))
        dispatched = self.dispatched_ids()
        self.assertEqual(len(dispatched), 2)
        self.assertNotEqual(dispatched[0], dispatched[1])
        first_settle = self.settlement(dispatched[0])
        self.assertEqual(Decimal(first_settle['amount']),
                         Decimal(self.reservation(dispatched[0])['amount']))
        retry_charge = Decimal(self.settlement(dispatched[1])['amount'])
        self.assertGreater(retry_charge, 0)
        self.assertLessEqual(retry_charge, Decimal(self.reservation(dispatched[1])['amount']))
        self.assertEqual(chat.budget.totals()[2], 0)

    def test_retry_request_not_sent_releases_only_its_own_reservation(self):
        cfg = replace(self.cfg, tools={})
        requests = []

        class VisionRejected(Exception):
            status_code = 400
            message = 'This model does not support image input.'

        def model(messages, **kwargs):
            requests.append([dict(message) for message in messages])
            if len(requests) == 1:
                raise VisionRejected()
            raise RequestNotSent('local preflight refused the retry')

        chat = Chat(cfg, self.store, Budget(self.store), Mock(side_effect=model),
                    output=lambda _: None)
        with self.assertRaises(RequestNotSent):
            chat.send('What is in this screenshot?', transient_images=[self.image_uri])
        dispatched = self.dispatched_ids()
        self.assertEqual(len(dispatched), 2)
        first_settle = self.settlement(dispatched[0])
        self.assertEqual(Decimal(first_settle['amount']),
                         Decimal(self.reservation(dispatched[0])['amount']))
        retry_settle = self.settlement(dispatched[1])
        self.assertEqual(Decimal(retry_settle['amount']), Decimal(0))
        self.assertEqual(retry_settle['accounting'], 'request-not-sent')
        self.assertEqual(chat.budget.totals()[2], 0)


if __name__ == '__main__':
    unittest.main()
