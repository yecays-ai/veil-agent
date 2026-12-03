import importlib.util
import json
import logging
import unittest

from veil.brain.background_tick import PeriodicBackgroundTick
from veil.brain.cognitive_consolidation import CognitiveConsolidator, parse_consolidation_output
from veil.brain.experience_provider import SituationEnvelope
from veil.brain.json_response import parse_json_object
from veil.brain.recall.recall_rotation import Cooldown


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

    def test_consolidation_accepts_legacy_importance_key_but_does_not_emit_governance(self):
        parsed = parse_consolidation_output(json.dumps({
            'cognition_updates': [],
            'importance_proposals': [{'memory_id': 'm1', 'proposed_importance': 10}],
            'experience_candidates': [{
                'kind': 'tool_lesson',
                'trigger_condition': 'when a local export fails',
                'guidance': 'inspect the actual error and choose the next step',
                'reason': 'Peter learned this from the attempt',
                'evidence_refs': ['tool:t1'],
                'experience_type': 'unverified_improvement',
                'origin_evidence_tier': 'L4_self_eval',
                'trial_tool': 'read_text_file',
            }],
        }))
        self.assertEqual(set(parsed), {'cognition_updates', 'experience_candidates',
                                       'event_moves', 'event_closures'})
        self.assertNotIn('trial_tool', parsed['experience_candidates'][0])

    def test_shared_json_parser_survives_removed_short_notes_module(self):
        self.assertEqual(parse_json_object('prefix {"operations": []} suffix'), {'operations': []})
        self.assertIsNone(importlib.util.find_spec('veil.brain.short_term_notes'))

    def test_removed_programmatic_semantic_modules_stay_removed(self):
        for name in (
            'veil.brain.relationship_semantic',
            'veil.brain.recall.context_signal',
            'veil.brain.recall.natural_association',
            'veil.brain.recall.leisure_association',
        ):
            self.assertIsNone(importlib.util.find_spec(name), name)
        self.assertFalse(hasattr(CognitiveConsolidator, '_preverify_facts_and_growth'))
        self.assertFalse(hasattr(CognitiveConsolidator, 'decide_pending_cognition'))
        self.assertNotIn('context_signal', SituationEnvelope.__dataclass_fields__)

    def test_legacy_association_state_is_readable_but_not_rewritten(self):
        state = Cooldown({
            'turn': 4, 'last': {'m1': 3},
            'association': {'key': 'm1', 'turn': 3, 'repeat': 2},
            'leisure_association': {'key': 'm2', 'turn': 2, 'repeat': 1},
        })
        self.assertEqual(state.snapshot(), {'turn': 4, 'last': {'m1': 3}})


if __name__ == '__main__':
    unittest.main()
