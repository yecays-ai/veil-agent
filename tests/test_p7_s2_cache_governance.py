import hashlib
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from veil.brain.cognitive_consolidation import CognitiveConsolidator, _normalise_experience
from veil.brain.experience_provider import experience_embedding_text
from veil.core.veil_agent import Store


class P7S2CacheGovernanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name))
        self.cfg = SimpleNamespace(id='peter', memory={'model': 'fake'})
        self.cons = CognitiveConsolidator(self.cfg, self.store, SimpleNamespace(), SimpleNamespace())

    def test_legacy_candidate_vector_survives_normalized_merge(self):
        row = {'id': 'legacy', 'kind': 'tool_lesson', 'status': 'confirmed',
               'trigger_condition': 'legacy task', 'guidance': 'Use checkpoint.'}
        state = self.cons._load_state()
        state['experience_candidates'] = [row]
        self.cons._save_state(state)
        projected = _normalise_experience(row)
        text = experience_embedding_text(projected)
        fingerprint = hashlib.sha256(text.encode()).hexdigest()
        self.assertTrue(self.cons.cache_experience_embedding(
            'legacy', fingerprint=fingerprint, model='fake', vector=[1.0, 0.0],
            vector_space='test-space'))
        saved = self.cons._load_state()['experience_candidates'][0]['trigger_embedding']
        self.assertEqual(saved['vector'], [1.0, 0.0])
        self.assertEqual(saved['vector_space'], 'test-space')

    def test_nonfinite_vector_is_not_persisted(self):
        row = {'id': 'bad', 'kind': 'tool_lesson', 'status': 'confirmed',
               'trigger_condition': 'bad vector', 'guidance': 'Retry carefully.'}
        state = self.cons._load_state()
        state['experience_candidates'] = [row]
        self.cons._save_state(state)
        for bad in (math.nan, math.inf, -math.inf):
            self.assertFalse(self.cons.cache_experience_embedding(
                'bad', fingerprint='fingerprint', model='fake', vector=[1.0, bad]))
        self.assertNotIn('trigger_embedding', self.cons._load_state()['experience_candidates'][0])

    def test_uncertain_candidate_also_caches_trigger_embedding(self):
        row = {'id': 'unc-1', 'kind': 'tool_lesson', 'status': 'uncertain',
               'trigger_condition': 'uncertain pattern', 'guidance': 'Verify before answering.'}
        state = self.cons._load_state()
        state['experience_candidates'] = [row]
        self.cons._save_state(state)
        projected = _normalise_experience(row)
        fingerprint = hashlib.sha256(experience_embedding_text(projected).encode()).hexdigest()
        self.assertTrue(self.cons.cache_experience_embedding(
            'unc-1', fingerprint=fingerprint, model='fake', vector=[0.6, 0.8],
            vector_space='test-space'))
        saved = self.cons._load_state()['experience_candidates'][0]
        self.assertEqual(saved['status'], 'uncertain')
        self.assertEqual(saved['trigger_embedding']['vector'], [0.6, 0.8])
if __name__ == '__main__':
    unittest.main()
