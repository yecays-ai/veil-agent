"""Exercise real capability files with a controlled two-writer interleaving."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from veil.core.capability_state import capability_record, record_capability_change
from veil.core.veil_agent import Store, UserError
from veil.tools.tools_agent import FilesystemTools


class CapabilityTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'data')
        self.manager = self.open_manager()
        self.manager._record_capabilities(['read_notes'])

    def open_manager(self):
        manager = FilesystemTools.__new__(FilesystemTools)
        manager.cfg = SimpleNamespace(id='fictional')
        manager.store = self.store
        manager.folder_name = 'workspace'
        manager.cap_path = self.store.root / 'fictional' / 'capabilities.json'
        manager.enabled = True
        return manager

    def read(self):
        return json.loads(self.manager.cap_path.read_text(encoding='utf-8'))

    def interleave(self, first, second):
        """Pause the first real replacement while a second transaction starts."""
        replacing, started, finished = (threading.Event() for _ in range(3))
        failures = []
        original = os.replace

        def replace(source, target):
            if threading.current_thread().name == 'cap-first':
                replacing.set()
                if not started.wait(3):
                    raise AssertionError('second writer did not start')
                # Old code completes the second replace here. With transaction
                # locking it waits for the first writer, so release after a bound.
                finished.wait(0.5)
            return original(source, target)

        def run(action, is_second=False):
            if is_second:
                started.set()
            try:
                action()
            except BaseException as exc:
                failures.append(exc)
            finally:
                if is_second:
                    finished.set()

        with patch('os.replace', side_effect=replace):
            a = threading.Thread(target=run, args=(first,), name='cap-first', daemon=True)
            b = threading.Thread(target=run, args=(second, True), daemon=True)
            a.start()
            self.assertTrue(replacing.wait(3), 'first writer did not reach replacement')
            b.start()
            a.join(5)
            b.join(5)
            self.assertFalse(a.is_alive() or b.is_alive(), 'capability transaction deadlocked')
        self.assertEqual(failures, [])
        self.assertTrue(self.manager.enabled)

    def test_manifest_writes_from_two_managers_keep_tools_enabled(self):
        other = self.open_manager()
        self.interleave(lambda: self.manager._record_capabilities(['read_notes', 'scribble']),
                        lambda: other._record_capabilities(['read_notes']))
        row = self.read()
        self.assertEqual(row['version'], 1)
        self.assertEqual(row['folder'], self.manager.folder_name)
        self.assertNotIn(str(self.root), json.dumps(row))
        self.assertEqual(row['tools'], {'read_notes': 'allow'})
        self.assertTrue(other.enabled)

    def test_change_record_and_manifest_write_preserve_each_other(self):
        self.interleave(lambda: record_capability_change(self.manager.cap_path, 'Fixture setting changed.'),
                        lambda: self.manager._record_capabilities(['read_notes', 'scribble', 'case_the_lab']))
        row = self.read()
        self.assertEqual(row['tools'], {'read_notes': 'allow', 'scribble': 'allow', 'case_the_lab': 'allow'})
        self.assertIn('Fixture setting changed.', [item['text'] for item in row['capability_updates']])
        self.assertIn('Fixture setting changed.', capability_record(self.manager.cap_path))
        self.assertIn('scribble: unavailable → allow', capability_record(self.manager.cap_path))
        self.assertIn('case_the_lab: unavailable → allow', capability_record(self.manager.cap_path))
        self.manager._record_capabilities(['read_notes'])
        self.assertIn('scribble: allow → unavailable', capability_record(self.manager.cap_path))

    def test_failed_replace_keeps_original_and_stops_tools(self):
        before = self.manager.cap_path.read_bytes()
        with patch('veil.core.capability_state.os.replace', side_effect=OSError('fictional storage failure')):
            with self.assertRaises(UserError):
                self.manager._record_capabilities(['scribble'])
        self.assertEqual(self.manager.cap_path.read_bytes(), before)
        self.assertFalse(self.manager.enabled)


    def test_utc_entry_reads_as_local_time(self):
        import time

        from veil.core.capability_state import local_stamp
        if not hasattr(time, 'tzset'):
            self.skipTest('time zone switching needs tzset')
        old = os.environ.get('TZ')
        os.environ['TZ'] = 'Asia/Shanghai'
        time.tzset()
        try:
            self.assertEqual(local_stamp('2026-10-25T22:20:59.123+00:00'), '2026-10-26 06:20 local time')
        finally:
            if old is None:
                os.environ.pop('TZ', None)
            else:
                os.environ['TZ'] = old
            time.tzset()


    def test_record_capability_change_error_uses_generic_or_caller_context(self):
        from veil.core.agent_types import UserError
        from veil.core.capability_state import record_capability_change

        bad = self.root / 'bad-caps.json'
        bad.write_text('[]', encoding='utf-8')
        with self.assertRaises(UserError) as generic:
            record_capability_change(bad, 'something changed')
        self.assertNotIn('未切换自主活动状态', str(generic.exception))
        with self.assertRaises(UserError) as scoped:
            record_capability_change(bad, 'something changed', failure_context='未切换夜间安静时段')
        self.assertIn('未切换夜间安静时段', str(scoped.exception))


if __name__ == '__main__':
    unittest.main()
