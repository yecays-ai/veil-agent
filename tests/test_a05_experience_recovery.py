"""Experience recovery accepts durable, verified drafts without overriding user changes."""
import json
import unittest

from test_experience_memory import DAY1, Fixture, long_talk, row

NARRATIVE = 'she said that she wanted to change the whole memory system tonight'


class A05RecoveryTests(Fixture):
    def due_english_conversation(self):
        self.add([row(DAY1, '10:00', 'user', NARRATIVE + ' ' + 'filler ' * 600, 'u0')])
        self.clock[0] = f'{DAY1}T12:00:00+08:00'

    def review(self, source, item, **fields):
        self.store.append(self.feature.path, dict(kind='manual-review', source_key=source, items=[item], **fields))

    def recovery_state(self, source, ref, status, **fields):
        self.store.append(self.feature.path, dict(kind='recovery-state', source_key=source, ref=ref, status=status, **fields))

    def test_viewing_status_before_first_run_does_not_pin_old_chat(self):
        self.due_english_conversation()
        self.feature.status()
        self.assertFalse(self.feature._events())
        self.clock[0] = '2026-11-30T12:00:00+08:00'
        self.assertEqual(self.feature.run_if_due(force=True), 'not_due')
        self.assertEqual(self.requests, [])

    def test_missing_message_ids_are_recovered_from_verified_chat_source(self):
        self.add([row(DAY1, '10:00', 'user', 'We finished the small garden plan.', 'u0', edited_at=f'{DAY1}T10:45:00+08:00')])
        self.review('chat:12-u0', dict(ref='d0', kind='entry', title='Garden plan',
                                      draft='We finished the small garden plan.'),
                    message_ids=[], time=f'{DAY1}T11:00:00+08:00')
        self.feature = self.make()  # historical draft imported at startup
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(self.feature.recovery_summary()['recovered'], 1)
        self.assertEqual(len(self.memory.items), 1)

    def test_stale_or_recalled_sources_never_write_even_with_cached_ids(self):
        self.add([row(DAY1, '10:00', 'user', 'Visible evidence.', 'valid'),
                  row(DAY1, '10:01', 'user', 'Recalled evidence.', 'recalled', recalled=True)])
        for number, source, status in [(0, 'chat:deleted', 'needs-source'),
                                       (1, 'chat:12-recalled', 'needs-review'),
                                       (2, 'chat:12-valid|deleted', 'pending')]:
            ref = f'd{number}'
            self.review(source, dict(ref=ref, kind='entry', title='Draft', draft='Unsupported.'), message_ids=['12-valid'])
            self.recovery_state(source, ref, status)
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.feature.recovery_summary()['archived'], 3)
        self.assertFalse(self.memory.items)

    def test_legacy_draft_uses_original_failure_time_even_if_imported_after_edit(self):
        from veil.brain.storage.primitives import legacy_failure_ref

        self.add([row(DAY1, '10:00', 'user', 'New place.', 'u0', edited_at=f'{DAY1}T11:00:00+08:00')])
        draft = dict(kind='entry', title='Trip', draft='Old place.')
        failure = dict(draft, source_key='chat:12-u0', time=f'{DAY1}T10:30:00+08:00')
        self.store.append(self.feature.failures_path, failure)
        for item in (dict(draft, failure_time=failure['time']), dict(draft, ref=legacy_failure_ref(failure))):
            self.review('chat:12-u0', item, message_ids=['12-u0'], legacy=True, time=f'{DAY1}T12:00:00+08:00')
        self.assertEqual(self.feature._recover_pending(force=True)['written'], 0)
        self.assertEqual(self.feature.recovery_summary()['archived'], 2)
        self.assertFalse(self.memory.items)

    def test_locked_drafts_do_not_starve_later_visible_legacy_source(self):
        self.add([row(DAY1, '10:00', 'user', 'Visible evidence.', 'valid')])
        self.memory.items['locked'] = {'title': 'Locked', 'content': 'Original'}
        self.feature.sidecar.set_locked('locked', True)
        for number in range(3):
            source = 'chat:12-valid'
            ref = f'd{number}'
            self.review(source, dict(ref=ref, kind='update', id='locked', seen='Original', draft='Changed.'),
                        message_ids=['12-valid'], time=f'{DAY1}T10:30:00+08:00')
            self.recovery_state(source, ref, 'needs-review')
        self.review('legacy-batch', dict(ref='later', kind='entry', title='Visible', draft='Visible evidence.'),
                    message_ids=['12-valid'], time=f'{DAY1}T11:00:00+08:00')
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.feature = self.make()  # historical draft imported at startup
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(self.feature.recovery_summary()['recovered'], 1)
        self.assertEqual(self.memory.items['locked']['content'], 'Original')

    def test_already_imported_legacy_draft_recovers_without_duplicating_ledger_key(self):
        stamp = f'{DAY1}T10:00:00+08:00'
        draft = 'Visible evidence.'
        source = 'chat:12-valid'
        self.add([row(DAY1, '10:00', 'user', draft, 'valid')])
        self.store.append('fake/experience-memory-failures.jsonl', {
            'time': stamp, 'stage': 'fix', 'kind': 'entry', 'title': 'Legacy',
            'draft': draft, 'source_key': source,
        })
        import hashlib
        digest = hashlib.sha1(draft.encode()).hexdigest()
        identity = hashlib.sha1('\0'.join(
            [stamp, 'fix', source, 'None', 'None', 'Legacy', digest]).encode()).hexdigest()[:16]
        self.review('', dict(ref='legacy:' + identity, kind='entry', title='Legacy', draft=draft), legacy=True)
        self.feature = self.make()  # historical draft imported at startup
        self.assertEqual(self.feature.run_if_due(), 'written')
        self.assertEqual(self.feature.recovery_summary()['recovered'], 1)
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.feature.recovery_summary()['total'], 1)
        self.assertEqual(len(self.memory.items), 1)

    def test_startup_normalizes_legacy_receipts_once_without_reopening_finished_drafts(self):
        path = self.feature.path
        for key in ('closed', 'newer'):
            self.store.append(path, {'kind': 'deferred-update', 'deferred_key': key, 'memory_id': key,
                                     'seen': 'original', 'text': 'surviving draft'})
        self.recovery_state('newer', 'deferred', 'archived')
        self.store.append(path, {'kind': 'deferred-applied', 'deferred_key': 'newer'})
        self.store.append(path, {'kind': 'deferred-conflict', 'deferred_key': 'closed'})
        original = (self.store.root / path).read_bytes()
        worker = self.make()
        self.assertEqual({r['source_key']: r['status'] for r in worker.recovery_items()},
                         {'closed': 'historical', 'newer': 'archived'})
        rewritten = (self.store.root / path).read_bytes()
        self.assertNotIn(b'deferred-update', rewritten)
        self.make()
        self.assertEqual((self.store.root / path).read_bytes(), rewritten)
        backups = list((self.store.root / path).parent.glob('archive/experience-reviews-*/experience-memory.jsonl'))
        self.assertEqual([p.read_bytes() for p in backups], [original])

    def test_verified_source_does_not_bypass_update_safety(self):
        self.add([row(DAY1, '10:00', 'user', 'Visible evidence.', 'valid')])
        self.memory.items['m1'] = {'title': 'Original', 'content': 'Original'}
        self.review('chat:12-valid', dict(ref='update1', kind='update', id='m1', seen='Original',
                                         draft='She pasted the header Bearer example'), message_ids=['12-valid'])
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.memory.items['m1']['content'], 'Original')
        self.assertEqual(self.feature.recovery_summary()['archived'], 1)

    def test_legacy_fact_mismatch_cannot_rewrite_from_a_still_current_version(self):
        self.add([row(DAY1, '10:00', 'user', 'We fixed seven tests.', 'valid')])
        self.memory.items['m1'] = {'title': 'Original', 'content': 'We fixed seven tests.'}
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'update-pending-review', 'source_key': 'chat:12-valid', 'message_ids': ['12-valid'],
            'memory_id': 'm1', 'seen': 'We fixed seven tests.', 'draft': 'We fixed seventy tests.',
        })
        self.feature = self.make()  # restart after importing this historical ledger
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.memory.items['m1']['content'], 'We fixed seven tests.')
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
        self.assertEqual(len(self.memory.items), 0)
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.feature.recovery_summary()['archived'], 15)

    def sensitive_batch(self, *, mixed=False):
        draft = 'password: invalid'
        self.due_english_conversation()
        entries = [{'title': 'secret', 'text': draft}]
        if mixed:
            entries.append({'title': 'valid', 'text': 'A separate concise experience.'})
        self.tidy('written' if mixed else 'skipped', entries)
        return draft

    def test_rejected_entry_survives_checkpoint_without_bypassing_quality_gate(self):
        draft = self.sensitive_batch()
        checkpoint = next(r for r in reversed(self.feature._events()) if r['kind'] == 'checkpoint')
        self.assertEqual(len(checkpoint['unfixed']), 1)
        self.assertNotIn(draft, json.dumps(checkpoint))
        self.assertNotIn(draft, json.dumps(self.feature.status()))
        self.assertIn('secret-like', self.feature.recovery_items()[0]['problem'])
        restarted = self.make()
        self.assertEqual(restarted.run_if_due(force=True), 'not_due')
        self.assertEqual(len(self.memory.items), 0)
        self.assertGreaterEqual(restarted.recovery_summary()['archived'], 1)
        self.assertEqual(restarted.run_if_due(force=True), 'not_due')

    def test_valid_later_entry_keeps_original_index_when_earlier_entry_is_rejected(self):
        draft = self.sensitive_batch(mixed=True)
        first = next(r for r in self.feature._events() if r['kind'] == 'entry')
        self.assertEqual(first['entry_index'], 1)
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn(draft, json.dumps(self.requests))
        self.assertEqual(self.feature.recovery_summary()['needs-review'], 1)

    def test_ring_eviction_keeps_legacy_draft_in_the_ledger(self):
        self.store.append('fake/experience-memory-failures.jsonl', {
            'time': f'{DAY1}T09:00:00+08:00', 'stage': 'fix', 'what': 'unfixed_draft',
            'kind': 'entry', 'title': 'legacy', 'draft': 'a legacy draft', 'problem': 'word for word',
        })
        self.feature = self.make()
        self.assertEqual(self.feature.run_if_due(), 'not_due')
        self.assertEqual(self.feature.recovery_summary()['archived'], 1)
        for number in range(25):
            self.feature._record_failure('fix', 'unfixed_draft', kind='entry', title=f'e{number}',
                                         draft=f'draft {number}', problem='word for word')
        self.assertEqual(len(self.store.read('fake/experience-memory-failures.jsonl')), 20)
        self.assertEqual(self.feature.recovery_summary()['archived'], 1)

    def test_update_pending_review_is_visible_and_not_announced_as_entry_pending(self):
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'update-pending-review', 'memory_id': 'm-update',
            'source_key': 'chat:old', 'covers': ['2026-11-12T10:00+08:00', '2026-11-12T11:00+08:00'],
            'draft': 'a rewrite that dropped a fact', 'time': f'{DAY1}T12:00:00+08:00',
        })
        self.feature = self.make()  # restart after importing this historical ledger
        summary = self.feature.recovery_summary()
        self.assertEqual(summary['needs-review'], 1)
        self.assertEqual(summary['items'][0]['kind'], 'update')
        # A pending review must not block a normal due tidy or be reported as an entry queue.
        self.add(long_talk(DAY1))
        self.tidy('written', [{'title': 'new', 'text': '一段新的记忆。'}], force=True)
        self.assertEqual(len(self.memory.items), 1)


if __name__ == '__main__':
    unittest.main()
