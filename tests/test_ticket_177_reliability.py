"""Recovery contracts for the local cost ledger, desktop snapshots and message recall."""
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.chat.interactions import RecallRejected
from veil.core.agent_types import UserError
from veil.core.veil_agent import Budget, Character, Chat, Store
from veil.windows.desktop_icons import (
    DesktopIcon, DesktopIconsError, DesktopIconsManager, DisplayMetrics, FakeDesktopIconsBackend,
)


class InterruptedBudgetTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.provider = {'model': 'fixture', 'max_input_tokens': 1000, 'input_cny_per_million': Decimal(2),
                         'cached_input_cny_per_million': Decimal(1), 'output_cny_per_million': Decimal(8)}
        self.cfg = SimpleNamespace(provider=self.provider, id='fixture', max_output_tokens=100)

    def test_restart_counts_sent_attempts_and_estimates_once_without_charging_unsent_attempts(self):
        stamp = '2026-10-01T10:00:00+08:00'
        for key, accounting, sent, amount in (
            ('unsent', '', False, '0'), ('sent', '', True, '0.2'),
            ('embed', 'embedding-estimate', False, '0.2'),
            ('voice', 'minimax-voice', False, '0'), ('voice-sent', 'minimax-voice', True, '0.2'),
        ):
            row = {'type': 'reserve', 'id': key, 'period': stamp, 'amount': '0.2',
                   'character': 'fixture', 'model': 'fixture', 'category': 'chat' if accounting else 'autonomy'}
            if accounting:
                row['accounting'] = accounting
            self.store.append('costs.jsonl', row)
            if sent:
                self.store.append('costs.jsonl', {'type': 'dispatch', 'id': key})
        budget = Budget(self.store)
        rows = self.store.read('costs.jsonl')
        settled = {row['id']: row for row in rows if row['type'] == 'settle'}
        self.assertEqual({key: Decimal(row['amount']) for key, row in settled.items()},
                         dict(unsent=Decimal(0), sent=Decimal('0.2'), embed=Decimal('0.2'),
                              voice=Decimal(0), **{'voice-sent': Decimal('0.2')}))
        self.assertEqual(settled['sent']['accounting'], 'chat-recovered')
        self.assertEqual(budget.totals(stamp)[::2], (Decimal('0.6'), Decimal(0)))
        self.assertEqual(budget.category_totals('fixture', stamp='2026-10-02T10:00:00+08:00'), (0, 0))
        Budget(self.store)
        self.assertEqual(self.store.read('costs.jsonl'), rows)

    def test_declared_attempt_usage_can_settle_over_bound_without_relaxing_the_default(self):
        budget = Budget(self.store)
        charged, _ = budget.reserve(self.cfg)
        budget.mark_dispatched(charged)
        self.assertGreater(budget.totals()[2], 0)
        self.assertTrue(budget.settle(charged, self.cfg, 500, 5000, 0, tolerate_over_bound=True))
        refunded, _ = budget.reserve(self.cfg)
        with self.assertRaises(UserError):
            budget.settle(refunded, self.cfg, 500, 5000, 0)
        self.assertTrue(budget.release_not_sent(refunded))
        embedding = budget.estimate('fixture', 'embedding', 100, Decimal(2))
        with self.assertRaises(UserError):
            budget.settle_estimate(embedding, accounting='embedding-usage',
                                   settled_amount=Decimal('0.001'), usage_tokens=1000)
        rows = [r for r in self.store.read('costs.jsonl') if r['type'] == 'settle']
        charged_row = next(row for row in rows if row['id'] == charged)
        self.assertIn('usage-over-bound', charged_row['accounting'])
        self.assertEqual(charged_row['completion_tokens'], 5000)
        self.assertEqual(next(row for row in rows if row['id'] == refunded)['amount'], '0')
        self.assertEqual(len(rows), 2)


class SnapshotGuardTests(unittest.TestCase):
    def test_empty_layout_is_never_saved_and_no_icon_moves(self):
        with tempfile.TemporaryDirectory() as directory:
            metrics = DisplayMetrics(resolution=(1920, 1080), auto_arrange=False,
                                     monitors=[{'id': 0, 'left': 0, 'top': 0, 'right': 1920,
                                                'bottom': 1080, 'is_primary': True}])
            icons = [DesktopIcon('a_file', 'a.txt', 'file', 20, 20)]
            backend = FakeDesktopIconsBackend(icons=icons, metrics=metrics)
            manager = DesktopIconsManager(store=Store(Path(directory)), character_id='peter', backend=backend)
            with self.assertRaises(DesktopIconsError):
                manager.take_snapshot(icons=[])
            self.assertEqual(manager.list_snapshots(), [])
            # The snapshot of an arrangement is exactly the layout that was validated.
            result = manager.arrange_icons([{'icon_id': 'a_file', 'x': 300, 'y': 300}])
            saved, = manager.list_snapshots(limit=1)
            self.assertEqual(saved['snapshot_id'], result['snapshot_id'])
            self.assertEqual((saved['icons'][0]['x'], saved['icons'][0]['y']), (20, 20))


class RecallExpiryTests(unittest.TestCase):
    def test_expired_recall_keeps_the_message_and_distinguishes_storage_failure(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        provider = dict(model='fake-model', base_url='https://example.invalid/v1', api_key='fake', max_input_tokens=6000)
        cfg = Character('test', 'Test', 'persona', 20, 128, provider, 'fake', tools={'enabled': False})
        store = Store(root / 'data')
        for role, mid in (('user', 'u1'), ('assistant', 'a_old')):
            store.append('test/chat.jsonl', {'role': role, 'content': 'fictional', 'message_id': mid,
                                           'request_id': 'r1', 'time': '2026-10-31T10:00:00+08:00'})
        chat = Chat(cfg, store, Budget(store), Mock())
        with self.assertRaisesRegex(RecallRejected, '两分钟'):
            chat.recall_message('a_old', role='assistant')
        with self.assertRaises(RecallRejected):
            chat.recall_message('missing', role='assistant')
        self.assertFalse(store.read('test/chat.jsonl')[-1].get('recalled'))
        with patch.object(chat, '_chat_rows', side_effect=UserError('本机账本损坏')):
            with self.assertRaisesRegex(UserError, '账本损坏') as caught:
                chat.check_recallable('a_old', 'assistant')
        self.assertNotIsInstance(caught.exception, RecallRejected)
