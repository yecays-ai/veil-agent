import importlib.util
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('repo_health', ROOT / 'scripts' / 'repo_health.py')
repo_health = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(repo_health)


class SnapshotTests(unittest.TestCase):
    def test_report_contains_real_counts_and_honest_missing_states(self):
        report = repo_health.build_report(history_weeks=1)
        self.assertEqual(report['schema'], 1)
        self.assertGreater(report['totals']['production_lines'], 0)
        self.assertGreater(report['totals']['test_lines'], 0)
        self.assertEqual(report['totals']['production_lines'],
                         report['categories'][0]['lines'])
        self.assertGreater(report['totals']['automation_lines'], 0)
        snapshot = repo_health.snapshot(report['revision']['hash'])
        for name, category in (
            ('maintenance/app.js', 'automation'), ('veil/core/veil_agent.py', 'production'),
            ('desktop/ui/src/App.tsx', 'production'), ('desktop/ui/src/liveChat.ts', 'production'),
            ('desktop/ui/phone/PhoneHomeShell.tsx', 'production'),
            ('desktop/bookkeeping/src/App.tsx', 'production'),
            ('tests/test_chat.py', 'tests'), ('desktop/tests/ui.test.cjs', 'tests'),
            ('docs/PRODUCT_PREMISE.md', 'docs'),
        ):
            with self.subTest(path=name):
                self.assertEqual(snapshot['files'][name]['category'], category)
                self.assertGreater(snapshot['files'][name]['lines'], 0)
        for excluded in (
            'desktop/ui/src/constants/legacyEmoji.js',
            'desktop/ui/src/components/vendor/chat-photo-stack.js',
            'desktop/ui/src/components/vendor/audio-recorder/hooks/useAudioRecorder.ts',
        ):
            with self.subTest(excluded=excluded):
                self.assertEqual(repo_health.category_of(excluded), ('excluded', True))
                self.assertNotIn(excluded, snapshot['files'])
        self.assertTrue(report['large_files'])
        self.assertTrue(all(row['category'] in {'production', 'tests'} for row in report['large_files']))
        self.assertIn('recent_commits', report)
        self.assertTrue(report['recent_commits'])
        week = report['week']
        self.assertIn('added', week)
        self.assertIn('production_net', week)

    def test_desktop_module_classification_covers_current_and_historical_paths(self):
        cases = (
            # Current React/TS frontend and Electron shell paths
            ('desktop/ui/src/App.tsx', 'desktop/ui'),
            ('desktop/ui/src/liveChat.ts', 'desktop/ui'),
            ('desktop/ui/src/index.css', 'desktop/ui'),
            ('desktop/ui/index.html', 'desktop/ui'),
            ('desktop/ui/phone/PhoneHomeShell.tsx', 'desktop/phone'),
            ('desktop/ui/phone/styles/shell.css', 'desktop/phone'),
            ('desktop/ui/phone.html', 'desktop/phone'),
            ('desktop/bookkeeping/src/App.tsx', 'desktop/bookkeeping'),
            ('desktop/bookkeeping/src/ledger/ledger.ts', 'desktop/bookkeeping'),
            ('desktop/bookkeeping/src/index.css', 'desktop/bookkeeping'),
            ('desktop/main.cjs', 'desktop/shell'),
            ('desktop/screen-pop.js', 'desktop/pet'),
            ('desktop/mobile-push-sw.js', 'desktop/mobile'),
            # Legacy flat paths kept readable for 26-week history
            ('desktop/workspace-memory.js', 'desktop/workspace'),
            ('desktop/mobile-chat.js', 'desktop/mobile'),
            ('desktop/chat.js', 'desktop/chat'),
            ('desktop/fold-settings.js', 'desktop/chat'),
            ('desktop/desktop-visual-system.css', 'desktop/chat'),
            ('desktop/pet.js', 'desktop/pet'),
            ('desktop/glass.css', 'desktop/styles'),
            ('desktop/diagnostics-page.js', 'desktop/other'),
        )
        for path, expected in cases:
            with self.subTest(path=path):
                module = repo_health.module_of(path)
                self.assertEqual(module, expected)
                self.assertIn(module, repo_health.MODULE_LABELS)
                self.assertNotEqual(repo_health.MODULE_LABELS[module], module)

    def test_shrink_watch_requires_module_context(self):
        current = {
            'categories': {key: {'files': 0, 'lines': 0} for key in repo_health.CATEGORY_INFO},
            'modules': {'veil/brain': {'files': 2, 'lines': 1000}},
            'files': {
                'veil/brain/a.py': {'category': 'production', 'lines': 500, 'module': 'veil/brain'},
                'veil/brain/b.py': {'category': 'production', 'lines': 500, 'module': 'veil/brain'},
            },
        }
        previous = {
            'categories': {},
            'modules': {'veil/brain': {'files': 2, 'lines': 1000}},
            'files': {
                'veil/brain/a.py': {'category': 'production', 'lines': 800, 'module': 'veil/brain'},
                'veil/brain/b.py': {'category': 'production', 'lines': 200, 'module': 'veil/brain'},
            },
        }
        rows = repo_health.shrink_watch(current, previous)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['path'], 'veil/brain/a.py')
        self.assertEqual(rows[0]['module_delta_7d'], 0)
        # Moving the whole file into its sibling must still show the same warning.
        del current['files']['veil/brain/a.py']
        current['files']['veil/brain/b.py']['lines'] = 1000
        rows = repo_health.shrink_watch(current, previous)
        self.assertEqual([(row['path'], row['delta_7d']) for row in rows],
                         [('veil/brain/a.py', -800)])


if __name__ == '__main__':
    unittest.main()
