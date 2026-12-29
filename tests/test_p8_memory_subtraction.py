import logging
import unittest

from veil.brain.background_tick import PeriodicBackgroundTick
from veil.brain.storage.primitives import parse_json_object


class P8MemorySubtractionTests(unittest.TestCase):
    def test_background_tick_reports_callback_failure_and_keeps_running(self):
        class StopAfterOneTick:
            def __init__(self):
                self.calls = 0

            def wait(self, _seconds):
                self.calls += 1
                return self.calls > 1

            def is_set(self):
                return False

        tick = PeriodicBackgroundTick('p8-test', 1, lambda _stopped: 1 / 0)
        tick._stop = StopAfterOneTick()
        with self.assertLogs('veil.brain.background_tick', logging.ERROR) as logged:
            tick._run()
        self.assertIn('p8-test background tick failed', logged.output[0])

    def test_parser_rejects_ambiguous_objects_and_reads_fenced_json(self):
        self.assertIsNone(parse_json_object('draft {"entries": []} then {"entries": [1]}'))
        self.assertEqual(parse_json_object('```json\n{"entries": []}\n```'), {'entries': []})


if __name__ == '__main__':
    unittest.main()
