"""Legacy .md profile notes, new JSON, and corrupted JSON handled via LearnedContext."""
import tempfile
import unittest
from pathlib import Path

from veil.brain.learned_context import LearnedContext
from tests.test_learned_context import add_note


class ProfileNotesMigrationTests(unittest.TestCase):
    def test_legacy_md_new_json_and_corrupted_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            role_dir = root / 'legacy'
            role_dir.mkdir(parents=True)
            (role_dir / 'about-user.md').write_text('喜欢喝绿茶。\n', encoding='utf-8')
            lc = LearnedContext(root, 'legacy', {
                'file': 'about-user.json',
                'legacy_file': 'about-user.md',
                'facts_max_bytes': 60,
                'max_bytes': 60,
            })
            self.assertIn('喜欢喝绿茶', lc.context() or '')
            res, state, _ = add_note(lc, 'facts', '很长的一段' * 20)
            self.assertEqual(state, '被拒绝')
            self.assertIn('bytes', res)
            self.assertTrue((role_dir / 'about-user.md').read_text(encoding='utf-8').startswith('喜欢喝绿茶'))

            (root / 'broken').mkdir(parents=True)
            (root / 'broken' / 'learned-context.json').write_text('{not json', encoding='utf-8')
            lc_broken = LearnedContext(root, 'broken', {'file': 'learned-context.json'})
            with self.assertRaises(Exception):
                lc_broken.read()


if __name__ == '__main__':
    unittest.main()
