import importlib.util
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('repo_health', ROOT / 'scripts' / 'repo_health.py')
repo_health = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(repo_health)


class ClassificationTests(unittest.TestCase):
    def test_production_excludes_tests_and_generated_assets(self):
        self.assertEqual(repo_health.category_of('veil/core/veil_agent.py'), ('production', False))
        self.assertEqual(repo_health.category_of('desktop/chat.js'), ('production', False))
        self.assertEqual(repo_health.category_of('tests/test_chat.py'), ('tests', False))
        self.assertEqual(repo_health.category_of('desktop/tests/ui.test.cjs'), ('tests', False))
        self.assertEqual(repo_health.category_of('desktop/emoji-data.js'), ('excluded', True))

    def test_root_runtime_modules_are_counted_for_old_history(self):
        self.assertEqual(repo_health.category_of('event_memory.py'), ('production', False))
        self.assertEqual(repo_health.category_of('web_agent.py'), ('production', False))
        self.assertNotEqual(repo_health.category_of('test_old.py')[0], 'production')

    def test_historical_docs_are_not_production(self):
        self.assertEqual(repo_health.category_of('docs/tickets/001.md'), ('archive', False))
        self.assertEqual(repo_health.category_of('docs/PRODUCT_PREMISE.md'), ('docs', False))
        self.assertEqual(repo_health.category_of('STATUS.md'), ('docs', False))

    def test_non_code_and_third_party_files_stay_out_of_totals(self):
        self.assertEqual(repo_health.category_of('desktop/package-lock.json'), ('other', False))
        self.assertEqual(repo_health.category_of('.agents/skills/ticket/SKILL.md'), ('excluded', True))

    def test_desktop_modules_are_stable(self):
        self.assertEqual(repo_health.module_of('desktop/workspace-shell.css'), 'desktop/workspace')
        self.assertEqual(repo_health.module_of('desktop/chat.js'), 'desktop/chat')
        self.assertEqual(repo_health.module_of('desktop/mobile-bridge.js'), 'desktop/mobile')
        self.assertEqual(repo_health.module_of('veil/brain/event_memory.py'), 'veil/brain')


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
        for name in ('app.js', 'index.html', 'styles.css'):
            item = snapshot['files'][f'maintenance/{name}']
            self.assertEqual(item['category'], 'automation')
            self.assertGreater(item['lines'], 0)
        self.assertTrue(report['large_files'])
        self.assertTrue(all(row['category'] in {'production', 'tests'} for row in report['large_files']))
        self.assertIn('recent_commits', report)
        self.assertTrue(report['recent_commits'])
        week = report['week']
        self.assertIn('added', week)
        self.assertIn('production_net', week)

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
