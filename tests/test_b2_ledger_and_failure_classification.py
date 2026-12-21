"""B2: one requirement failure belongs to one budget identity; local failures prove themselves.

G1 S1: a frozen/local preflight rejection is a proven no-op and must not pause autonomy.
G1 S2: a local save that never calls the vector service books no vector cost, and a tight money
        limit must not block the local body save.
G1 S3: the real image rejection closes only the dispatched reservation.
"""
from test_brain_writer import seed_memory
from contextlib import closing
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

from embedding_fixture import embedding_client
from veil.brain.memory_agent import Memory
from veil.brain.storage import brain_authority, brain_writer
from veil.core.agent_types import RequestFailed, RequestNotSent
from veil.core.veil_agent import (ActivityState, Budget, Chat, Character, Store,
                                  load_character)
from veil.life.lab_preview import LabPreviewResult
from veil.system.runtime_monitor import RuntimeMonitor


def create_brain(store, role='fake'):
    database = store.root / role / 'brain.db'
    from veil.brain.storage.brain_authority import initialize

    initialize(database)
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
        self.monitor = RuntimeMonitor(self.store, 'fake', self.activity.enabled)
        self.memory = Memory(self.cfg, self.store, self.budget, Mock(),
                             runtime_monitor=self.monitor)
        self.addCleanup(self.memory.__exit__, None, None, None)

    def test_empty_local_write_is_not_sent_and_keeps_autonomy(self):
        with self.assertRaises(brain_authority.LocalWriteNotSent):
            self.memory.call('hold', {'content': ''})
        self.assertTrue(self.activity.enabled())
        self.assertEqual(self.monitor.snapshot()['code'], 'memory_operation_not_sent')

    def test_panel_title_edit_during_embedding_is_a_verified_no_write(self):
        from veil.brain.memory_native import NativeMemoryTools

        key = self.memory.created_id(self.memory.call('hold', {'content': 'Original body', 'title': 'Original'}))
        tools = NativeMemoryTools(self.memory)

        def edit_title(_text):
            ok, message = tools.panel_edit(key, {'title': 'Lan edited this'})
            self.assertTrue(ok, message)
            return [1.0, 0.0]

        self.embedding_sender(response=edit_title)
        with self.assertRaises(brain_writer.WriteConflict):
            self.memory.call('trace', {'bucket_id': key, 'content': 'Peter rewrite', 'title': 'Peter title'})
        self.assertEqual(self.monitor.snapshot()['code'], 'memory_operation_not_sent')
        self.assertEqual(self.monitor.snapshot()['classification'], 'safe_to_retry')
        self.assertEqual(self.query('SELECT body,title FROM memories'), [('Original body', 'Lan edited this')])

    def test_linked_hold_rolls_back_body_and_receipt_together(self):
        key = self.memory.created_id(self.memory.call('hold', {'content': 'earlier memory'}))
        path = self.memory.brain_authority.db_path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TRIGGER reject_link BEFORE INSERT ON sidecar_events WHEN NEW.kind='link' "
                       "BEGIN SELECT RAISE(ABORT,'stop at link'); END")
        args = {'content': 'later memory', 'link_to': key}
        with self.assertRaises(sqlite3.IntegrityError):
            self.memory.call('hold', args)
        self.assertEqual(self.monitor.snapshot()['classification'], 'safe_to_retry')
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(db.execute('SELECT body FROM memories').fetchall(), [('earlier memory',)])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM write_journal').fetchone()[0], 1)
            db.execute('DROP TRIGGER reject_link')
        later = self.memory.created_id(self.memory.call('hold', args))
        from veil.brain.storage.brain_read import BrainRead
        with BrainRead(path) as reader:
            self.assertEqual(reader.state(later)['links'], [key])

    def test_state_only_commit_has_proof_and_is_not_applied_again(self):
        key = self.memory.created_id(self.memory.call('hold', {'content': 'mutable state'}))
        for changes in ({'archive': True}, {'restore': True}, {'content': 'mutable state'}):
            with self.subTest(changes=changes):
                args = {'bucket_id': key, **changes}
                with patch.object(self.memory.brain_authority, 'acknowledge', side_effect=SystemExit):
                    with self.assertRaises(SystemExit):
                        self.memory.call('trace', args)
                with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
                    before = db.execute('SELECT count(*) FROM write_journal').fetchone()[0]
                reply = self.memory.call('trace', args)
                self.assertIn(key, reply)
                with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM write_journal').fetchone()[0], before)

    def test_failed_rollback_has_no_proof_of_no_write(self):
        connection = Mock(in_transaction=True)
        connection.rollback.side_effect = sqlite3.OperationalError('rollback failed')
        error = sqlite3.OperationalError('write failed')
        brain_writer._rolled_back(connection, error)
        self.assertFalse(getattr(error, 'not_sent', False))

    def test_lost_commit_ack_recovers_exact_result_and_only_original_monitor_fault(self):
        args = {'content': 'commit was durable', 'title': 'Lost acknowledgment'}
        with patch.object(self.memory.brain_authority, 'acknowledge', side_effect=OSError('unavailable')):
            with self.assertRaises(OSError):
                self.memory.call('hold', args)
        self.assertEqual(self.monitor.snapshot()['classification'], 'unknown')
        reply = self.memory.call('hold', args)
        self.assertEqual(self.monitor.snapshot()['code'], 'memory_operation_verified')
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
            rows = db.execute('SELECT id FROM memories').fetchall()
            self.assertEqual(rows, [(self.memory.created_id(reply),)])
            self.assertEqual(db.execute('SELECT count(*) FROM write_journal').fetchone()[0], 1)
        self.assertFalse((self.store.root / 'fake/memory/_agent/write-reconciliation.jsonl').exists())

    def test_legacy_hold_claim_blocks_repeat_with_interpretation_and_link(self):
        from veil.brain.memory_native import NativeMemoryTools
        previous = self.memory.created_id(self.memory.call('hold', {'title': 'Previous', 'content': 'fictional first'}))
        args = {'title': 'Shared memory', 'content': 'fictional second'}
        self.store.append('fake/memory/_agent/write-reconciliation.jsonl', {
            'operation_id': 'legacy-hold', 'status': 'submitted', 'fingerprint': self.memory.write_fingerprint(args),
        })
        reopened = Memory(self.cfg, self.store, self.budget, Mock(), runtime_monitor=self.monitor)
        reopened.embedder = lambda: None
        self.addCleanup(reopened.__exit__, None, None, None)
        native = NativeMemoryTools(reopened, 500)
        reopened.mark_surfaced((previous,))
        for links in ({}, {'link_to': previous}):
            with self.subTest(links=links):
                reply, _, _ = native.invoke('hold', {**args, **links, 'interpretation': 'fictional meaning'})
                self.assertIn('earlier save is unconfirmed', reply)
                self.assertEqual(self.query('SELECT id FROM memories'), [(previous,)])

    def test_verified_event_clears_only_the_unknown_write_state(self):
        self.monitor.observe_memory({'code': 'memory_operation_failed', 'tool': 'hold',
                                     'error_code': 'unknown', 'operation_id': 'original'})
        self.assertTrue(self.activity.enabled())
        self.monitor.observe_memory({'code': 'retry_succeeded', 'stage': 'mcp_verified',
                                     'tool': 'hold'})
        self.assertEqual(self.monitor.snapshot()['classification'], 'unknown')
        self.monitor.observe_memory({'code': 'memory_operation_verified', 'operation_id': 'other'})
        self.assertEqual(self.monitor.snapshot()['classification'], 'unknown')
        self.monitor.observe_memory({'code': 'memory_operation_verified', 'operation_id': 'original'})
        status = self.monitor.snapshot()
        self.assertEqual((status['classification'], status['code']),
                         ('safe_recovery', 'memory_operation_verified'))

    def embedding_sender(self, *, tokens=17, error=None, response=None):
        send = Mock(return_value=[1.0, 0.0], side_effect=error or response)
        self.memory._embedder = embedding_client(self.cfg, self.budget, send, tokens=tokens)
        return send

    def remember(self, body):
        return self.memory.call('hold', {'content': body})

    def query(self, sql, *args):
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
            return db.execute(sql, args).fetchall()

    def seed_pending(self, *bodies):
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
            return [seed_memory(db, {'body': body})['memory_id'] for body in bodies]

    def settle_log(self, count, *, start=0):
        rows = self.store.read('costs.jsonl')[start:]
        self.assertEqual([row['type'] for row in rows], ['reserve', 'dispatch', 'settle'] * count)
        self.assertEqual(len({row['id'] for row in rows}), count)
        self.assertEqual(self.budget.totals()[2], 0)
        out = []
        for reserve, dispatch, settled in zip(rows[::3], rows[1::3], rows[2::3]):
            self.assertEqual({row['id'] for row in (reserve, dispatch, settled)}, {reserve['id']})
            out.append((reserve, settled))
        return out

    def test_local_write_without_key_or_budget_then_metered_backfill(self):
        self.budget.daily = Decimal('0.00001')
        self.assertTrue(self.remember('no key').startswith('新建→'))
        send = self.embedding_sender(tokens=400)
        self.assertTrue(self.remember('no budget').startswith('新建→'))
        send.assert_not_called()
        self.assertEqual(self.query('SELECT body,vector_state FROM memories ORDER BY rowid'),
                         [('no key', 'pending'), ('no budget', 'pending')])
        self.settle_log(0)

        self.budget.daily = Decimal('0.000912')
        self.remember('new write')
        self.assertEqual([c.args[0] for c in send.call_args_list], ['new write', 'no key'])
        for reserve, settled in self.settle_log(2):
            self.assertEqual((settled['accounting'], settled['usage_tokens']), ('embedding-usage', 400))
            self.assertEqual(Decimal(settled['amount']), Decimal('0.0004'))
            self.assertEqual(Decimal(settled['released_amount']), Decimal(reserve['amount']) - Decimal('0.0004'))
        self.assertEqual(self.budget.totals(), (Decimal('0.0008'), Decimal('0.0008'), 0))
        self.assertEqual(self.query('SELECT body,vector_state FROM memories ORDER BY rowid'),
                         [('no key', 'ready'), ('no budget', 'pending'), ('new write', 'ready')])

    def eligible_rounds(self, *ticks):
        clock = Mock(wraps=brain_authority.time)
        clock.monotonic.side_effect = ticks
        self.enterContext(patch.object(brain_authority, 'time', clock))

    def test_unindexable_pending_rows_do_not_starve_later_memories(self):
        *_, later = self.seed_pending(*(f'unindexable {i}' for i in range(13)), 'viable backlog')
        send = self.embedding_sender(response=lambda text: [] if text.startswith('unindexable') else [1.0, 0.0])
        self.eligible_rounds(100, 160, 220)
        sends = [0]
        for i in range(3):
            self.remember(f'foreground {i}')
            sends.append(send.call_count)
        attempted = [c.args[0] for c in send.call_args_list]
        self.assertEqual([b - a for a, b in zip(sends, sends[1:])], [12, 4, 12])
        self.assertEqual(attempted.index('viable backlog'), 15)
        self.assertEqual(attempted.count('viable backlog'), 1)
        self.assertEqual(self.query('SELECT vector_state FROM memories WHERE id=?', later), [('ready',)])
        self.settle_log(len(attempted))

    def test_backfill_pauses_on_provider_outage_but_resumes_forward(self):
        self.seed_pending('outage hits here', 'waiting while provider is unavailable')

        def response(text):
            if text == 'outage hits here':
                raise ConnectionError('provider offline')
            return [1.0, 0.0]

        send = self.embedding_sender(response=response)
        self.eligible_rounds(100, 160)
        self.remember('foreground now')
        self.assertEqual([c.args[0] for c in send.call_args_list], ['foreground now', 'outage hits here'])
        self.remember('foreground when reconnected')
        self.assertEqual([c.args[0] for c in send.call_args_list][2:],
                         ['foreground when reconnected', 'waiting while provider is unavailable'])

    def test_event_projection_repair_and_dream_revision_use_the_same_budget(self):
        from veil.brain.event_memory import EventMemory

        send = self.embedding_sender()
        self.budget.daily = Decimal('0.00001')
        events = EventMemory(self.memory, model=None)
        first = events.record('The teal whale print.', 'Whale', at='2026-10-01')
        self.assertTrue(first['index_pending'])
        self.assertEqual(send.call_count, 0)
        self.budget.daily = Decimal('1')
        second = events.record('Biked home in the rain.', 'Cycling', at='2026-11-15')
        self.assertNotEqual(first['event_id'], second['event_id'])
        self.assertFalse(second['index_pending'])
        self.assertEqual(self.query("SELECT count(*) FROM memories WHERE vector_state='ready'"), [(2,)])
        mem = {'id': second['memory_id'], 'event_id': second['event_id'], 'whole': True, 'stage_count': 1,
               'event_story': events._event(second['event_id'])['story'],
               'body': self.memory.content_for(second['memory_id'])}
        result = events.apply_dream_revision(mem, {'story': 'Rain made the ride home feel quiet.', 'reason': 'tidy'})
        self.assertEqual(result, 'revised')
        self.assertEqual([c.args[0] for c in send.call_args_list], [
            'Biked home in the rain.',  # no grouping model: keyword candidates incur no embedding charge
            'The teal whale print.', 'Rain made the ride home feel quiet.'])  # backlog, Dream projection
        self.assertEqual([settled['usage_tokens'] for _, settled in self.settle_log(3)], [17] * 3)
        self.assertEqual(self.budget.totals(), (Decimal('0.000051'), Decimal('0.000051'), 0))

    def test_embedding_uncertainty_keeps_exact_reservation_identity_and_no_replay(self):
        for i, (error, accounting, charged) in enumerate((
            (RequestNotSent('no request was sent'), 'embedding-not-sent', False),
            (KeyboardInterrupt(), 'embedding-estimate', True),
            (RuntimeError('connection lost after send'), 'embedding-estimate', True),
        )):
            with self.subTest(error=type(error).__name__):
                send = self.embedding_sender(error=error)
                if isinstance(error, KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        self.remember(f'body {i}')
                else:
                    self.assertIn('索引待重试', self.remember(f'body {i}'))
                send.assert_called_once_with(f'body {i}')
                [(reserve, settled)] = self.settle_log(1, start=i * 3)
                self.assertEqual(settled['accounting'], accounting)
                self.assertEqual(Decimal(settled['amount']), Decimal(reserve['amount']) if charged else 0)
                if charged:
                    self.assertEqual(Decimal(reserve['amount']), Decimal('0.000512'))
        self.assertEqual(self.query('SELECT body FROM memories ORDER BY rowid'), [('body 0',), ('body 2',)])


class ImageRejectionBudgetIdentityTests(unittest.TestCase):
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

    def test_tool_image_rejection_books_the_failed_dispatch_without_text_retry(self):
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

        from veil.tools.tool_access import ToolBinding, ToolDirectory
        schema = SimpleNamespace(name='preview_lab_page', description='preview',
                                 inputSchema={'type': 'object', 'properties': {'path': {'type': 'string'}},
                                              'required': ['path'], 'additionalProperties': False})
        tools = ToolDirectory([ToolBinding(
            lambda: [schema], lambda name, args, approval, stop, owner: (
                LabPreviewResult('Page loaded: yes. Screenshot captured: yes.', image_uri), '成功', args['path']),
            lambda name, args: args.get('path', name))])

        class VisionRejected(Exception):
            status_code = 400
            message = 'This model does not support image input.'

        def model(messages, **kwargs):
            requests.append([dict(message) for message in messages])
            if len(requests) == 2:
                raise VisionRejected()
            return (first if len(requests) == 1 else final), 100, 20, 0, 'stop'

        chat = Chat(cfg, self.store, Budget(self.store), Mock(side_effect=model),
                    tools=tools, output=lambda _: None)
        with self.assertRaises(RequestFailed):
            chat.send('Preview my Lab page.')
        self.assertEqual(len(requests), 2)
        self.assertIn('image_url', json.dumps(requests[1]))
        dispatched = self.dispatched_ids()
        self.assertEqual(len(set(dispatched)), 2)
        rejected = dispatched[1]
        self.assertEqual(Decimal(self.settlement(rejected)['amount']),
                         Decimal(self.reservation(rejected)['amount']))
        self.assertEqual(chat.budget.totals()[2], 0)


if __name__ == '__main__':
    unittest.main()
