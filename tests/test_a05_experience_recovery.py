"""Ticket 478: A-05 recovery loop, fact-aware quote gate and durable pending state."""
import json
import unittest

from test_experience_memory import Fixture, row, long_talk, DAY1

FACT = 'I rebuilt 238 memory vectors for PR #469 and fixed 412-我看完了.txt; hybrid experience matching now works.'
NARRATIVE = 'she said that she wanted to change the whole memory system tonight'


class A05RecoveryTests(Fixture):
    def fixes(self, *pairs):
        self.replies.append(json.dumps({'fixes': [{'ref': ref, 'text': text} for ref, text in pairs]},
                                       ensure_ascii=False))
    def long_english(self, text):
        self.add([row(DAY1, '10:00', 'user', text + ' ' + 'filler ' * 600, 'u0')])

    def test_missing_message_ids_are_recovered_from_verified_chat_source(self):
        self.add([row(DAY1, '10:00', 'user', 'We finished the small garden plan.', 'u0')])
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'manual-review', 'source_key': 'chat:12-u0', 'message_ids': [],
            'items': [{'ref': 'd0', 'kind': 'entry', 'title': 'Garden plan',
                       'draft': 'We finished the small garden plan.'}],
            'time': f'{DAY1}T11:00:00+08:00',
        })
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(self.feature.recovery_summary()['recovered'], 1)
        self.assertEqual(len(self.ombre.items), 1)

    def test_stale_or_recalled_sources_never_write_even_with_cached_ids(self):
        self.add([row(DAY1, '10:00', 'user', 'Visible evidence.', 'valid'),
                  row(DAY1, '10:01', 'user', 'Recalled evidence.', 'recalled', recalled=True)])
        for number, source, status in [(0, 'chat:deleted', 'needs-source'),
                                       (1, 'chat:12-recalled', 'needs-review'),
                                       (2, 'chat:12-valid|deleted', 'pending')]:
            self.store.append('fake/experience-memory.jsonl', {
                'kind': 'manual-review', 'source_key': source, 'message_ids': ['12-valid'],
                'items': [{'ref': f'd{number}', 'kind': 'entry', 'title': 'Draft', 'draft': 'Unsupported.'}],
            })
            self.store.append('fake/experience-memory.jsonl', {
                'kind': 'recovery-state', 'source_key': source, 'ref': f'd{number}', 'status': status,
            })
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.feature.recovery_summary()['archived'], 3)
        self.assertFalse(self.ombre.items)

    def test_locked_drafts_do_not_starve_later_visible_legacy_source(self):
        self.add([row(DAY1, '10:00', 'user', 'Visible evidence.', 'valid')])
        self.ombre.items['locked'] = {'title': 'Locked', 'content': 'Original'}
        self.feature.sidecar.set_locked('locked', True)
        for number in range(3):
            source = 'chat:12-valid'
            self.store.append('fake/experience-memory.jsonl', {
                'kind': 'manual-review', 'source_key': source, 'message_ids': ['12-valid'],
                'items': [{'ref': f'd{number}', 'kind': 'update', 'id': 'locked',
                           'seen': 'Original', 'draft': 'Changed.'}],
                'time': f'{DAY1}T10:30:00+08:00',
            })
            self.store.append('fake/experience-memory.jsonl', {
                'kind': 'recovery-state', 'source_key': source, 'ref': f'd{number}', 'status': 'needs-review',
            })
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'manual-review', 'source_key': 'legacy-batch', 'message_ids': ['12-valid'],
            'items': [{'ref': 'later', 'kind': 'entry', 'title': 'Visible', 'draft': 'Visible evidence.'}],
            'time': f'{DAY1}T11:00:00+08:00',
        })
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(self.feature.recovery_summary()['recovered'], 1)
        self.assertEqual(self.ombre.items['locked']['content'], 'Original')

    def test_already_imported_legacy_draft_recovers_without_duplicating_ledger_key(self):
        stamp = f'{DAY1}T10:00:00+08:00'
        draft = 'Visible evidence.'
        source = 'chat:12-valid'
        self.add([row(DAY1, '10:00', 'user', draft, 'valid')])
        self.store.append('fake/experience-memory-failures.jsonl', {
            'time': stamp, 'stage': 'fix', 'kind': 'entry', 'title': 'Legacy',
            'draft': draft, 'source_key': source,
        })
        digest = self.feature._draft_hash(draft)
        identity = self.feature._draft_hash('\0'.join(
            [stamp, 'fix', source, 'None', 'None', 'Legacy', digest]))[:16]
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'manual-review', 'legacy': True, 'source_key': '',
            'items': [{'ref': 'legacy:' + identity, 'kind': 'entry', 'title': 'Legacy', 'draft': draft}],
        })
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(self.feature.recovery_summary()['recovered'], 1)
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.feature.recovery_summary()['total'], 1)
        self.assertEqual(len(self.ombre.items), 1)

    def test_verified_source_does_not_bypass_update_safety(self):
        self.add([row(DAY1, '10:00', 'user', 'Visible evidence.', 'valid')])
        self.ombre.items['m1'] = {'title': 'Original', 'content': 'Original'}
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'manual-review', 'source_key': 'chat:12-valid', 'message_ids': ['12-valid'],
            'items': [{'ref': 'update1', 'kind': 'update', 'id': 'm1',
                       'seen': 'Original', 'draft': 'She pasted the header Bearer example'}],
        })
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.ombre.items['m1']['content'], 'Original')
        self.assertEqual(self.feature.recovery_summary()['archived'], 1)

    def test_legacy_fact_mismatch_cannot_rewrite_from_a_still_current_version(self):
        self.add([row(DAY1, '10:00', 'user', 'We fixed seven tests.', 'valid')])
        self.ombre.items['m1'] = {'title': 'Original', 'content': 'We fixed seven tests.'}
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'update-pending-review', 'source_key': 'chat:12-valid', 'message_ids': ['12-valid'],
            'memory_id': 'm1', 'seen': 'We fixed seven tests.', 'draft': 'We fixed seventy tests.',
        })
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.ombre.items['m1']['content'], 'We fixed seven tests.')
        self.assertEqual(self.feature.recovery_summary()['archived'], 1)

    def test_fifteen_unverifiable_drafts_are_archived_only_in_isolated_ledger(self):
        for number in range(15):
            source_key = 'chat:missing' if number < 8 else ''
            self.store.append('fake/experience-memory.jsonl', {
                'kind': 'manual-review', 'source_key': source_key,
                'message_ids': ['missing'] if number < 8 else [],
                'items': [{'ref': f'd{number}', 'kind': 'entry', 'title': f'Draft {number}',
                           'draft': 'A draft without verified evidence.', 'problem': 'repeats a stretch'}],
                'time': f'{DAY1}T11:00:00+08:00',
            })
            if number < 8:
                self.store.append('fake/experience-memory.jsonl', {
                    'kind': 'recovery-state', 'source_key': source_key, 'ref': f'd{number}',
                    'status': 'needs-review', 'time': f'{DAY1}T11:01:00+08:00',
                })
        for _ in range(5):
            self.assertEqual(self.feature.run_if_due(), 'not_due')
        summary = self.feature.recovery_summary()
        self.assertEqual(summary['archived'], 15)
        self.assertEqual(summary['needs-review'] + summary['needs-source'], 0)
        self.assertEqual(len(self.ombre.items), 0)
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.feature.recovery_summary()['archived'], 15)

    def test_facts_filenames_numbers_and_technical_terms_are_not_rejected(self):
        self.long_english(FACT)
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': 'tech facts', 'text': FACT}])
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(list(self.ombre.items.values())[0]['content'], FACT)
        self.assertEqual(self.feature.recovery_summary()['total'], 0)

    def test_a_secret_draft_is_still_rejected_and_queued(self):
        secret_draft = 'She sent api_key: sk-testsecret1234567890 in chat.'
        self.long_english(NARRATIVE)
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': 'secret', 'text': secret_draft}])
        self.fixes(('d0', secret_draft))
        self.fixes(('d0', secret_draft))
        self.assertEqual(self.feature.run_if_due(), 'skipped')
        summary = self.feature.recovery_summary()
        self.assertEqual(summary['needs-review'], 1)
        self.assertEqual(summary['items'][0]['kind'], 'entry')
        self.assertIn('secret-like', self.store.read('fake/experience-memory-failures.jsonl')[-1]['problem'])

    def test_rejected_entry_survives_checkpoint_without_bypassing_quality_gate(self):
        secret_draft = 'She sent api_key: sk-testsecret1234567890 in chat.'
        self.long_english(NARRATIVE)
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': 'secret', 'text': secret_draft}])
        self.fixes(('d0', secret_draft))
        self.fixes(('d0', secret_draft))
        self.assertEqual(self.feature.run_if_due(), 'skipped')
        checkpoint = [r for r in self.store.read('fake/experience-memory.jsonl')
                      if r.get('kind') == 'checkpoint'][-1]
        self.assertEqual(len(checkpoint['unfixed']), 1)
        # A restarted process reads the same durable ledger but must not persist the rejected text.
        restarted = self.make()
        self.assertEqual(restarted.run_if_due(force=True), 'not_due')
        self.assertEqual(len(self.ombre.items), 0)
        self.assertGreaterEqual(restarted.recovery_summary()['archived'], 1)
        self.assertEqual(restarted.run_if_due(force=True), 'not_due')

    def test_valid_later_entry_keeps_original_index_when_earlier_entry_is_rejected(self):
        secret_draft = 'She sent api_key: sk-testsecret1234567890 in chat.'
        self.long_english(NARRATIVE)
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.reply([{'title': 'secret', 'text': secret_draft},
                    {'title': 'valid', 'text': 'A separate concise experience.'}])
        self.fixes(('d0', secret_draft))
        self.fixes(('d0', secret_draft))
        self.assertEqual(self.feature.run_if_due(), 'written')
        entries = [row for row in self.store.read('fake/experience-memory.jsonl') if row.get('kind') == 'entry']
        self.assertEqual(entries[0]['entry_index'], 1)
        self.assertEqual(self.feature.recovery_summary()['needs-review'], 1)

    def test_ring_eviction_keeps_legacy_draft_in_the_ledger(self):
        self.store.append('fake/experience-memory-failures.jsonl', {
            'time': f'{DAY1}T09:00:00+08:00', 'stage': 'fix', 'what': 'unfixed_draft',
            'kind': 'entry', 'title': 'legacy', 'draft': 'a legacy draft', 'problem': 'word for word',
        })
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.feature.recovery_summary()['archived'], 1)
        for number in range(25):
            self.feature._record_failure('fix', 'unfixed_draft', kind='entry', title=f'e{number}',
                                         draft=f'draft {number}', problem='word for word')
        self.assertEqual(len(self.store.read('fake/experience-memory-failures.jsonl')), 20)
        self.assertEqual(self.feature.recovery_summary()['archived'], 1)

    def test_unreadable_is_repaired_once_then_saved(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.replies += ['not json', json.dumps({'entries': [{'title': 'new', 'text': '一段新的记忆。'}]},
                                                ensure_ascii=False)]
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(len(self.requests), 2)
        repair = '\n'.join(str(message.get('content') or '') for message in self.requests[1])
        self.assertIn('Previous invalid reply:', repair)
        self.assertIn('Required top-level JSON key(s): entries, updates.', repair)
        self.assertEqual(self.feature.status()['last']['kind'], 'checkpoint')
        self.assertEqual(self.store.read('fake/experience-memory-failures.jsonl')[0]['what'], 'unreadable')

    def test_unreadable_repair_is_bounded(self):
        self.add(long_talk(DAY1))
        self.clock[0] = f'{DAY1}T12:00:00+08:00'
        self.replies += ['not json', 'still not json']
        with self.assertRaises(Exception):
            self.feature.run_if_due()
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.store.read('fake/experience-memory-failures.jsonl')[-1]['format_retried'], 1)

    def test_update_pending_review_is_visible_and_not_announced_as_entry_pending(self):
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'update-pending-review', 'memory_id': 'm-update',
            'source_key': 'chat:old', 'covers': ['2026-11-12T10:00+08:00', '2026-11-12T11:00+08:00'],
            'draft': 'a rewrite that dropped a fact', 'time': f'{DAY1}T12:00:00+08:00',
        })
        summary = self.feature.recovery_summary()
        self.assertEqual(summary['needs-review'], 1)
        self.assertEqual(summary['items'][0]['kind'], 'update')
        # A pending review must not block a normal due tidy or be reported as an entry queue.
        self.add(long_talk(DAY1))
        self.reply([{'title': 'new', 'text': '一段新的记忆。'}])
        self.assertEqual(self.feature.run_if_due(force=True), 'written')
        self.assertEqual(len(self.ombre.items), 1)


if __name__ == '__main__':
    unittest.main()
