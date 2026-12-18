"""Ticket 199: lifecycle-aware ledger reconciliation, JSONL diagnosis/repair, unverified-cost guard.

Only fictional data in temporary folders; nothing here touches a real ledger."""
import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from veil.system import backup_restore
from veil.system import data_repair
from veil.system import ledger_recovery as ledger
from veil.core.veil_agent import Budget, BudgetExceeded, Store, UserError

DAY = '2026-11-01T10:00:00+08:00'


def row(kind, request_id, **fields):
    base = {'type': kind, 'id': request_id, 'time': DAY}
    if kind == 'reserve':
        base.update(period=DAY, amount='0.5', character='fixture', model='m', category='chat')
    if kind == 'settle':
        base.update(amount='0.3')
    base.update(fields)
    return (json.dumps(base, ensure_ascii=False) + '\n').encode('utf-8')


def ledger_bytes(*rows):
    return b''.join(rows)


class ReadLinesTests(unittest.TestCase):
    def test_torn_tail_missing_newline_and_garbage_are_told_apart(self):
        raw = row('reserve', 'a') + b'not json\n' + b'5\n' + row('dispatch', 'a') + b'{"type": "settle", "id'
        problems = {line.number: problem for line, problem in
                    ledger.find_problems(ledger.read_lines(raw), cost_ledger=True)}
        self.assertEqual(problems, {2: 'invalid-json', 3: 'not-an-object', 5: 'torn-tail'})
        complete_without_newline = row('reserve', 'a').rstrip(b'\n')
        self.assertEqual(ledger.read_lines(complete_without_newline)[0].problem, 'no-newline')

    def test_cost_rows_are_checked_the_way_budget_reads_them(self):
        for bad, expected in (({'type': 'mystery', 'id': 'x'}, 'unknown-type'),
                              ({'type': 'settle', 'id': ''}, 'missing-id'),
                              ({'type': 'settle', 'id': 'x', 'amount': 'abc'}, 'invalid-amount'),
                              ({'type': 'settle', 'id': 'x', 'amount': '-1'}, 'invalid-amount'),
                              ({'type': 'reserve', 'id': 'x', 'amount': '1'}, 'invalid-period')):
            self.assertEqual(ledger.check_cost_row(bad), expected)


class MergeTests(unittest.TestCase):
    def test_requests_after_the_backup_keep_their_whole_lifecycle(self):
        backup = ledger_bytes(row('reserve', 'old'), row('settle', 'old'), row('reserve', 'open'),
                              row('dispatch', 'open'))
        current = ledger_bytes(row('reserve', 'old'), row('settle', 'old'), row('reserve', 'open'),
                               row('dispatch', 'open'), row('settle', 'open', amount='0.4'),
                               row('reserve', 'new'), row('dispatch', 'new'), row('settle', 'new'))
        result = ledger.merge_cost_ledgers(backup, current)
        self.assertEqual(result.new_requests, 1)
        self.assertEqual(result.completed, 1)  # the settle of the request the backup left open
        self.assertFalse(result.unverified)
        kinds = [(r['type'], r['id']) for r in map(json.loads, result.merged.splitlines())]
        for step in (('reserve', 'new'), ('dispatch', 'new'), ('settle', 'new'), ('settle', 'open')):
            self.assertEqual(kinds.count(step), 1)
        ledger.validate_cost_ledger(result.merged)

    def test_merging_twice_changes_nothing(self):
        backup = ledger_bytes(row('reserve', 'a'))
        current = ledger_bytes(row('reserve', 'a'), row('settle', 'a'), row('reserve', 'b'))
        once = ledger.merge_cost_ledgers(backup, current).merged
        twice = ledger.merge_cost_ledgers(once, current)
        self.assertEqual(twice.merged, once)
        self.assertEqual((twice.new_requests, twice.completed), (0, 0))

    def test_disagreement_keeps_backup_row_and_saves_the_other_version(self):
        backup = ledger_bytes(row('reserve', 'a'), row('settle', 'a', amount='0.3'))
        current = ledger_bytes(row('reserve', 'a'), row('settle', 'a', amount='0.9'))
        result = ledger.merge_cost_ledgers(backup, current)
        self.assertEqual(result.merged, backup)
        self.assertEqual([item['kind'] for item in result.evidence], ['conflict'])
        self.assertIn('0.9', result.evidence[0]['preview'])

    def test_duplicate_step_with_different_content_in_the_backup_is_evidence(self):
        backup = ledger_bytes(row('reserve', 'a'), row('settle', 'a'), row('settle', 'a', amount='0.9'))
        result = ledger.merge_cost_ledgers(backup, ledger_bytes(row('reserve', 'a')))
        self.assertEqual([e['kind'] for e in result.evidence], ['backup-duplicate-conflict'])

    def test_bad_period_dates_are_rejected(self):
        for period in ('2026-13-45', 'tomorrow', 20261101, None):
            self.assertEqual(ledger.check_cost_row({'type': 'reserve', 'id': 'x', 'amount': '1',
                                                    'period': period}), 'invalid-period')

    def test_unreadable_current_lines_become_evidence_never_zero_cost(self):
        backup = ledger_bytes(row('reserve', 'a'))
        current = ledger_bytes(row('reserve', 'a')) + b'{"type": "settle", "id": "a", "amo'
        result = ledger.merge_cost_ledgers(backup, current)
        self.assertEqual(result.merged, backup)
        self.assertEqual(result.evidence[0]['kind'], 'unreadable-current-line')
        self.assertTrue(result.unverified)


class BudgetGuardTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.directory.name))
        self.budget = Budget(self.store, clock=lambda: DAY)

    def tearDown(self):
        self.directory.cleanup()

    def test_upgrade_still_recovers_an_unsettled_workbench_estimate(self):
        request_id, _ = self.budget.reserve_amount('fixture', 'm', '0.12', 'workbench-estimate')
        self.assertEqual(self.budget.recover_interrupted(), 1)
        settled = next(r for r in self.store.read('costs.jsonl')
                       if r['type'] == 'settle' and r['id'] == request_id)
        self.assertEqual(Decimal(settled['amount']), Decimal('0.12'))
        self.assertEqual(settled['accounting'], 'workbench-estimate-recovered')
        self.assertEqual(self.budget.recover_interrupted(), 0)

    def test_embedding_recovery_distinguishes_new_unsent_and_legacy_unknown(self):
        legacy, _ = self.budget.reserve_amount('fixture', 'm', '0.12', 'embedding-estimate')
        unsent, _ = self.budget.estimate('fixture', 'm', 1000, 10)
        sent, _ = self.budget.estimate('fixture', 'm', 1000, 10)
        self.budget.mark_dispatched(sent)
        for key, accounting, dispatched in (
            ('chat-unsent', '', False), ('chat-sent', '', True),
            ('voice-unsent', 'minimax-voice', False), ('voice-sent', 'minimax-voice', True),
        ):
            row = {'type': 'reserve', 'id': key, 'period': '2026-10-01T10:00:00+08:00',
                   'amount': '0.2', 'character': 'fixture', 'model': 'm', 'category': 'chat'}
            if accounting:
                row['accounting'] = accounting
            self.store.append('costs.jsonl', row)
            if dispatched:
                self.store.append('costs.jsonl', {'type': 'dispatch', 'id': key})
        self.assertEqual(self.budget.reconcile_unsettled({'embedding-estimate'}, request_ids=[unsent]), 1)
        self.assertEqual(self.budget.recover_interrupted(), 6)
        settled = {row['id']: row for row in self.store.read('costs.jsonl') if row['type'] == 'settle'}
        amounts = {key: Decimal(row['amount']) for key, row in settled.items()}
        self.assertEqual(amounts, {
            legacy: Decimal('0.12'), unsent: Decimal(0), sent: Decimal('0.01'),
            'chat-unsent': Decimal(0), 'chat-sent': Decimal('0.2'),
            'voice-unsent': Decimal(0), 'voice-sent': Decimal('0.2'),
        })
        self.assertEqual(settled['chat-sent']['accounting'], 'chat-recovered')
        self.assertEqual(self.budget.category_totals('fixture', stamp='2026-10-02T10:00:00+08:00'), (0, 0))
        self.assertEqual(self.budget.recover_interrupted(), 0)

    def test_embedding_settles_actual_usage_above_the_reservation(self):
        from types import SimpleNamespace
        from veil.brain.storage.brain_authority import settle_vector_billing, start_vector_billing

        cfg = SimpleNamespace(id='fixture', memory={'model': 'fixture-vector', 'input_cny_per_million': '10'})
        embedding = SimpleNamespace(embed=lambda _: [0.1, 0.2], usage_tokens=2000)
        reservation, meter, rate = start_vector_billing(self.budget, cfg, embedding, 1000)
        self.assertEqual(meter.embed('synthetic query'), [0.1, 0.2])
        settle_vector_billing(self.budget, reservation, meter, rate)
        self.assertEqual(self.budget.totals(), (Decimal('0.02'), Decimal('0.02'), Decimal(0)))
        rows = [r for r in self.store.read('costs.jsonl') if r['id'] == reservation[0]]
        self.assertEqual([r['type'] for r in rows], ['reserve', 'dispatch', 'settle'])
        self.assertEqual(rows[-1]['accounting'], 'embedding-usage+usage-over-bound')
        # Default settle/settle_estimate still refuse over-bound amounts without opt-in.
        chat_cfg = SimpleNamespace(id='fixture', max_output_tokens=100, provider={
            'model': 'm', 'max_input_tokens': 1000, 'input_cny_per_million': Decimal(2),
            'cached_input_cny_per_million': Decimal(1), 'output_cny_per_million': Decimal(8),
        })
        refunded, _ = self.budget.reserve(chat_cfg)
        with self.assertRaises(UserError):
            self.budget.settle(refunded, chat_cfg, 500, 5000, 0)
        self.assertTrue(self.budget.release_not_sent(refunded))
        over = self.budget.estimate('fixture', 'embedding', 100, Decimal(2))
        with self.assertRaises(UserError):
            self.budget.settle_estimate(over, accounting='embedding-usage',
                                        settled_amount=Decimal('0.001'), usage_tokens=1000)

    def test_unverified_costs_stop_new_paid_requests_until_verified(self):
        reservation = self.budget.reserve_amount('fixture', 'm', '0.1', 'chat')
        ledger.mark_unverified(self.store.root, 'restore-reconciliation', 1, 'costs-unverified.jsonl')
        with self.assertRaisesRegex(BudgetExceeded, '待核实'):
            self.budget.reserve_amount('fixture', 'm', '0.1', 'chat')
        with self.assertRaisesRegex(BudgetExceeded, '待核实'):
            self.budget.estimate('fixture', 'm', 10, 1)
        self.assertIn('待核实', self.budget.cost_lines()[0])
        # A request that already left the machine can still be settled.
        self.assertTrue(self.budget.settle_estimate(reservation, accounting='chat'))
        ledger.archive_marker(self.store.root)
        self.budget.reserve_amount('fixture', 'm', '0.1', 'chat')


def make_project(root, costs=None, chat=None):
    (root / 'data' / 'fixture').mkdir(parents=True)
    (root / 'characters' / 'fixture').mkdir(parents=True)
    (root / 'persona').mkdir()
    (root / '.env').write_bytes(b'FAKE=1\n')
    (root / 'persona' / 'fixture.md').write_bytes(b'fiction')
    (root / 'characters' / 'fixture' / 'character.toml').write_text(
        'name = "F"\npersona = "persona/fixture.md"\n', encoding='utf-8')
    (root / 'data' / 'costs.jsonl').write_bytes(costs if costs is not None else b'')
    (root / 'data' / 'fixture' / 'chat.jsonl').write_bytes(chat if chat is not None else b'{"role":"user"}\n')


class RestoreReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.source, self.target, self.backups = (self.base / 'source', self.base / 'target', self.base / 'bk')
        self.source.mkdir()
        self.target.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def _backup(self, ledger_data):
        make_project(self.source, ledger_data)
        return backup_restore.create_backup(self.source, self.backups, desktop_dir=None)[0]

    def _restore(self, backup, notices):
        return backup_restore.restore_backup(backup, self.target, replace=True, confirm=lambda _: 'RESTORE',
                                             desktop_dir=None, notice=notices.append)

    def test_restoring_an_old_backup_keeps_costs_recorded_after_it(self):
        backup = self._backup(ledger_bytes(row('reserve', 'old'), row('settle', 'old', amount='0.3')))
        make_project(self.target, ledger_bytes(
            row('reserve', 'old'), row('settle', 'old', amount='0.3'),
            row('reserve', 'later', amount='2'), row('dispatch', 'later'), row('settle', 'later', amount='1.5')))
        notices = []
        self._restore(backup, notices)
        store = Store(self.target / 'data')
        day, month, pending = Budget(store, clock=lambda: DAY).totals()
        self.assertEqual((day, pending), (Decimal('1.8'), Decimal('0')))
        self.assertFalse(ledger.is_unverified(self.target / 'data'))
        self.assertTrue(any('对账' in text for text in notices))
        rows = store.read('costs.jsonl')
        self.assertEqual([r['type'] for r in rows if r['id'] == 'later'], ['reserve', 'dispatch', 'settle'])

    def test_unconfirmable_costs_pause_paid_requests_and_are_kept(self):
        backup = self._backup(ledger_bytes(row('reserve', 'a'), row('settle', 'a', amount='0.3')))
        make_project(self.target, ledger_bytes(row('reserve', 'a'), row('settle', 'a', amount='0.9'))
                     + b'{"type": "settle", "id": "zz", "amo')
        notices = []
        self._restore(backup, notices)
        data = self.target / 'data'
        self.assertTrue(ledger.is_unverified(data))
        evidence = [json.loads(line) for line in (data / ledger.UNVERIFIED_EVIDENCE).read_text().splitlines()]
        self.assertEqual(sorted(item['kind'] for item in evidence), ['conflict', 'unreadable-current-line'])
        budget = Budget(Store(data), clock=lambda: DAY)
        with self.assertRaises(BudgetExceeded):
            budget.reserve_amount('fixture', 'm', '0.1', 'chat')
        # The kept ledger still reads normally and the backup's amount stands.
        self.assertEqual(budget.totals()[0], Decimal('0.3'))

    def test_a_rerun_after_an_interruption_still_finds_the_original_ledger(self):
        backup = self._backup(ledger_bytes(row('reserve', 'old'), row('settle', 'old')))
        make_project(self.target, ledger_bytes(row('reserve', 'old'), row('settle', 'old'),
                                               row('reserve', 'later'), row('settle', 'later')))
        original = backup_restore.os.replace
        calls = {'n': 0}

        def die(source, destination):
            calls['n'] += 1
            result = original(source, destination)
            if calls['n'] == 4:
                raise KeyboardInterrupt
            return result

        with mock.patch.object(backup_restore.os, 'replace', side_effect=die):
            with self.assertRaises(KeyboardInterrupt):
                self._restore(backup, [])
        self._restore(backup, [])
        ids = {r['id'] for r in Store(self.target / 'data').read('costs.jsonl')}
        self.assertEqual(ids, {'old', 'later'})


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        make_project(self.root, ledger_bytes(row('reserve', 'a'), row('settle', 'a')),
                     b'{"n":1}\n{"n":2}\n{"n":3, "tex')
        self.chat = self.root / 'data' / 'fixture' / 'chat.jsonl'

    def tearDown(self):
        self.temp.cleanup()

    def test_diagnose_names_the_problem_and_changes_nothing(self):
        before = self.chat.read_bytes()
        text = '\n'.join(data_repair.diagnose(self.root, self.chat))
        self.assertIn('第 3 行', text)
        self.assertIn('写到一半', text)
        self.assertEqual(self.chat.read_bytes(), before)

    def test_repair_saves_original_quarantines_verbatim_and_deletes_nothing(self):
        before = self.chat.read_bytes()
        notices = []
        with self.assertRaises(backup_restore.BackupError):
            data_repair.repair(self.root, self.chat, confirm=lambda _: 'no', notice=notices.append)
        self.assertEqual(notices, data_repair.diagnose(self.root, self.chat))
        self.assertIn('第 16 字节', '\n'.join(notices))
        self.assertEqual(self.chat.read_bytes(), before)
        outcome = data_repair.repair(self.root, self.chat, confirm=lambda _: 'REPAIR', notice=lambda _: None)
        self.assertEqual(Path(outcome['original_copy']).read_bytes(), before)
        self.assertEqual(Path(outcome['quarantine']).read_bytes(), b'{"n":3, "tex')
        self.assertEqual(Store(self.root / 'data').read('fixture/chat.jsonl'), [{'n': 1}, {'n': 2}])
        Store(self.root / 'data').append('fixture/chat.jsonl', {'n': 4})  # appending works again
        self.assertFalse(ledger.is_unverified(self.root / 'data'))  # chat repair does not block payments

    def test_repair_refuses_to_replace_bytes_that_changed_after_the_scan(self):
        before = self.chat.read_bytes()
        changed = before + b' changed'
        def confirm(_):
            self.chat.write_bytes(changed)
            return 'REPAIR'

        with self.assertRaises(backup_restore.BackupError):
            data_repair.repair(self.root, self.chat, confirm=confirm, notice=lambda _: None)
        self.assertEqual(self.chat.read_bytes(), changed)

    def test_complete_last_line_without_newline_only_gets_its_newline(self):
        self.chat.write_bytes(b'{"n":1}\n{"n":2}')
        data_repair.repair(self.root, self.chat, confirm=lambda _: 'REPAIR', notice=lambda _: None)
        self.assertEqual(self.chat.read_bytes(), b'{"n":1}\n{"n":2}\n')
        self.assertEqual(list((self.root / 'data' / 'fixture').glob('*.corrupt-*')), [])

    def test_a_damaged_cost_ledger_is_never_zeroed_it_pauses_paid_requests(self):
        costs = self.root / 'data' / 'costs.jsonl'
        costs.write_bytes(ledger_bytes(row('reserve', 'a')) + b'{"type": "settle", "id": "a", "am\n'
                          + row('reserve', 'b'))
        outcome = data_repair.repair(self.root, costs, confirm=lambda _: 'REPAIR', notice=lambda _: None)
        self.assertEqual(Path(outcome['quarantine']).read_bytes(), b'{"type": "settle", "id": "a", "am\n')
        evidence = (self.root / 'data' / 'costs-unverified.jsonl').read_text(encoding='utf-8')
        self.assertIn('repair-quarantined', evidence)
        self.assertTrue(ledger.is_unverified(self.root / 'data'))
        budget = Budget(Store(self.root / 'data'), clock=lambda: DAY)
        with self.assertRaises(BudgetExceeded):
            budget.reserve_amount('fixture', 'm', '0.1', 'chat')
        self.assertIn('待核实', '\n'.join(data_repair.ledger_status(self.root)))
        with self.assertRaises(backup_restore.BackupError):
            data_repair.ledger_verify(self.root, confirm=lambda _: 'yes', notice=lambda _: None)
        self.assertTrue(ledger.is_unverified(self.root / 'data'))
        data_repair.ledger_verify(self.root, confirm=lambda _: 'VERIFIED', notice=lambda _: None)
        self.assertFalse(ledger.is_unverified(self.root / 'data'))
        self.assertTrue(list((self.root / 'data').glob('costs-unverified.verified-*.json')))
        self.assertTrue(Path(outcome['quarantine']).exists())

    def test_repair_refuses_while_an_interrupted_restore_marker_exists(self):
        (self.root / backup_restore.RECOVERY_MARKER_NAME).write_text('{}', encoding='utf-8')
        with self.assertRaises(backup_restore.BackupError):
            data_repair.repair(self.root, self.chat, confirm=lambda _: 'REPAIR', notice=lambda _: None)
        self.assertEqual(self.chat.read_bytes(), b'{"n":1}\n{"n":2}\n{"n":3, "tex')

    def test_unreadable_or_empty_marker_keeps_the_pause_and_cannot_be_verified(self):
        data = self.root / 'data'
        (data / ledger.UNVERIFIED_MARKER).write_text('not json', encoding='utf-8')
        self.assertTrue(ledger.is_unverified(data))
        self.assertIn('仍然有效', '\n'.join(data_repair.ledger_status(self.root)))
        with self.assertRaises(backup_restore.BackupError):
            data_repair.ledger_verify(self.root, confirm=lambda _: 'VERIFIED', notice=lambda _: None)
        self.assertTrue(ledger.is_unverified(data))
        (data / ledger.UNVERIFIED_MARKER).write_text('{"items": []}', encoding='utf-8')
        with self.assertRaises(backup_restore.BackupError):
            data_repair.ledger_verify(self.root, confirm=lambda _: 'VERIFIED', notice=lambda _: None)
        self.assertTrue(ledger.is_unverified(data))
        (data / ledger.UNVERIFIED_MARKER).write_text('not json', encoding='utf-8')
        ledger.mark_unverified(data, 'x', 1, 'costs-unverified.jsonl')  # never overwrites it
        self.assertEqual((data / ledger.UNVERIFIED_MARKER).read_text(encoding='utf-8'), 'not json')

    def test_a_pause_in_the_old_data_survives_and_nothing_is_settled_while_paused(self):
        old, new = self.root / 'old', self.root / 'new'
        old.mkdir()
        new.mkdir()
        ledger.append_evidence(old, [{'kind': 'x', 'n': 1}])
        ledger.mark_unverified(old, 'repair-quarantined', 1, ledger.UNVERIFIED_EVIDENCE)
        self.assertTrue(ledger.carry_unverified(old, new))
        self.assertTrue(ledger.is_unverified(new))
        self.assertEqual(ledger.append_evidence(new, [{'kind': 'x', 'n': 1}]), 0)
        # damaged and non-object evidence lines are carried over byte for byte, not dropped or fatal
        with open(old / ledger.UNVERIFIED_EVIDENCE, 'ab') as handle:
            handle.write(b'garbage\n[1, 2]\n')
        ledger.carry_unverified(old, new)
        carried = (new / ledger.UNVERIFIED_EVIDENCE).read_bytes()
        self.assertIn(b'garbage\n', carried)
        self.assertIn(b'[1, 2]\n', carried)
        ledger.carry_unverified(old, new)
        self.assertEqual((new / ledger.UNVERIFIED_EVIDENCE).read_bytes(), carried)
        # an unterminated last line in the target is not glued to what is appended
        glue_old, glue_new = self.root / 'gold', self.root / 'gnew'
        glue_old.mkdir()
        glue_new.mkdir()
        ledger.mark_unverified(glue_old, 'x', 1, ledger.UNVERIFIED_EVIDENCE)
        (glue_old / ledger.UNVERIFIED_EVIDENCE).write_bytes(b'{"kind": "new"}\n')
        (glue_new / ledger.UNVERIFIED_EVIDENCE).write_bytes(b'{"kind": "tail"}')
        ledger.carry_unverified(glue_old, glue_new)
        self.assertEqual((glue_new / ledger.UNVERIFIED_EVIDENCE).read_bytes(),
                         b'{"kind": "tail"}\n{"kind": "new"}\n')
        torn = self.root / 'torn'
        torn.mkdir()
        (torn / ledger.UNVERIFIED_EVIDENCE).write_bytes(b'{"kind": "half"')
        ledger.append_evidence(torn, [{'kind': 'z'}])
        self.assertEqual((torn / ledger.UNVERIFIED_EVIDENCE).read_bytes(), b'{"kind": "half"\n{"kind": "z"}\n')
        # an unreadable marker still brings the evidence file along
        broken_old, broken_new = self.root / 'bold', self.root / 'bnew'
        broken_old.mkdir()
        broken_new.mkdir()
        (broken_old / ledger.UNVERIFIED_MARKER).write_text('???', encoding='utf-8')
        (broken_old / ledger.UNVERIFIED_EVIDENCE).write_bytes(b'{"kind": "y"}\n')
        ledger.carry_unverified(broken_old, broken_new)
        self.assertEqual((broken_new / ledger.UNVERIFIED_EVIDENCE).read_bytes(), b'{"kind": "y"}\n')
        self.assertTrue(ledger.is_unverified(broken_new))
        directory = tempfile.TemporaryDirectory()
        try:
            store = Store(Path(directory.name))
            budget = Budget(store, clock=lambda: DAY)
            budget.reserve_amount('fixture', 'm', '0.1', 'chat')
            ledger.mark_unverified(store.root, 'x', 1, ledger.UNVERIFIED_EVIDENCE)
            self.assertEqual(budget.recover_interrupted(), 0)
        finally:
            directory.cleanup()

    def test_repair_refuses_a_symlinked_data_folder(self):
        real = self.root / 'realdata'
        (self.root / 'data').rename(real)
        try:
            os.symlink(real, self.root / 'data', target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        with self.assertRaises(backup_restore.BackupError):
            data_repair.diagnose(self.root, self.root / 'data' / 'fixture' / 'chat.jsonl')

    def test_refuses_files_outside_data_and_while_veil_runs(self):
        outside = self.root / 'outside.jsonl'
        outside.write_bytes(b'x\n')
        with self.assertRaises(backup_restore.BackupError):
            data_repair.diagnose(self.root, outside)
        lock = backup_restore._FileLock(self.root / 'data' / 'session.lock', create=True)
        try:
            with self.assertRaises(backup_restore.BackupError):
                data_repair.repair(self.root, self.chat, confirm=lambda _: 'REPAIR', notice=lambda _: None)
        finally:
            lock.close()

    def test_store_errors_tell_the_user_which_command_to_run(self):
        store = Store(self.root / 'data')
        with self.assertRaises(UserError) as caught:
            store.read('fixture/chat.jsonl')
        self.assertIn('veil.system.data_repair diagnose --file', str(caught.exception))
        with self.assertRaises(UserError) as caught:
            store.append('fixture/chat.jsonl', {'n': 9})
        self.assertIn('veil.system.data_repair diagnose --file', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
