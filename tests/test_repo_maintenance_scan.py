import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'repo_maintenance_scan', ROOT / 'scripts' / 'repo_maintenance_scan.py')
scan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scan)


class VultureParsingTests(unittest.TestCase):
    def test_windows_paths_and_variable_findings(self):
        text = (
            "veil\\brain\\recall.py:109: unused variable 'activation' (100% confidence, 1 line)\n"
            "veil\\windows\\icons.py:275: unused variable 'hdc' (100% confidence, 1 line)\n"
        )
        rows = scan.vulture_findings(text)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['path'], 'veil/brain/recall.py')
        self.assertEqual(rows[0]['line'], 109)
        self.assertEqual(rows[0]['confidence'], 100)
        self.assertEqual(rows[0]['kind'], 'advice')
        self.assertTrue(rows[0]['id'])
        self.assertEqual(rows[0]['id'], scan.vulture_findings(text)[0]['id'])

    def test_unknown_lines_are_ignored(self):
        self.assertEqual(scan.vulture_findings('not a vulture line'), [])


class RadonParsingTests(unittest.TestCase):
    def test_only_high_complexity_blocks_are_kept_and_sorted(self):
        data = {
            'veil/a.py': [
                {'type': 'function', 'name': 'small', 'lineno': 1, 'endline': 5, 'complexity': 7, 'rank': 'B'},
                {'type': 'function', 'name': 'big', 'lineno': 10, 'endline': 30, 'complexity': 44, 'rank': 'F'},
                {'type': 'function', 'name': 'medium', 'lineno': 40, 'endline': 60, 'complexity': 24, 'rank': 'D'},
            ],
            'veil/b.py': [
                {'type': 'function', 'name': 'huge', 'lineno': 2, 'endline': 50, 'complexity': 80, 'rank': 'F'},
            ],
        }
        rows, total = scan.radon_findings(json.dumps(data), limit=2)
        self.assertEqual(total, 3)
        self.assertEqual([row['symbol'] for row in rows], ['huge', 'big'])
        self.assertEqual(rows[0]['rank'], 'F')
        self.assertEqual(rows[0]['length'], 49)
        self.assertTrue(rows[0]['source_url'].endswith('#L2'))

    def test_malformed_json_fails_closed(self):
        with self.assertRaises(json.JSONDecodeError):
            scan.radon_findings('{', limit=2)


class CodeQLTests(unittest.TestCase):
    def test_report_keeps_candidate_locations_but_not_raw_tool_messages(self):
        driver = {'tool': {'driver': {'rules': [
            {'id': 'py/unreachable-except', 'shortDescription': {'text': 'Unreachable except'}},
        ]}}}
        hit = {
            'ruleId': 'py/unreachable-except',
            'message': {'text': 'Private scan detail should not be published'},
            'locations': [{'physicalLocation': {
                'artifactLocation': {'uri': 'tools/writer.py'}, 'region': {'startLine': 25},
            }}],
        }
        noise = {'ruleId': 'py/empty-except'}
        rows, skipped = scan.codeql_findings(
            {'runs': [{**driver, 'results': [hit, noise]}]}, 'veil')
        self.assertEqual(skipped, 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['path'], rows[0]['line'], rows[0]['kind']),
                         ('veil/tools/writer.py', 25, 'potential'))
        self.assertEqual(rows[0]['message'], 'Unreachable except')
        successful = {'status': 'ok', 'id': 'codeql', 'findings': rows}
        self.assertEqual(scan.summary_for([successful])['by_kind']['potential'], 1)
        self.assertEqual(scan.summary_for([{**successful, 'findings': []}])['by_kind']['potential'], 0)
        self.assertIsNone(scan.summary_for([scan.run_codeql(None)])['by_kind']['potential'])
        self.assertIsNone(scan.summary_for([successful])['by_kind']['error'])
        self.assertIsNone(scan.summary_for([successful])['by_kind']['advice'])


    def test_review_applies_only_to_a_unique_unchanged_occurrence(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'a.py'
            source = 'def f():\n    before()\n    old()\n    after()\n    return None\n'
            path.write_text(source, encoding='utf-8')
            item = {'rule': 'py/example', 'path': 'a.py', 'line': 3}
            scan.apply_codeql_review([item], {}, root)
            self.assertEqual(item['review'], 'pending')
            decisions = {item['review_key']: 'dismissed'}
            path.write_text('# moved down\n' + source, encoding='utf-8')
            item['line'] = 4
            scan.apply_codeql_review([item], decisions, root)
            self.assertEqual(item['review'], 'dismissed')
            flow = {**item, 'flow_key': 'new-flow'}
            scan.apply_codeql_review([flow], decisions, root)
            self.assertEqual(flow['review'], 'pending')
            same_rule = {**item, 'line': 6}
            scan.apply_codeql_review([item, same_rule], decisions, root)
            self.assertEqual((item['review'], same_rule['review']), ('dismissed', 'pending'))
            path.write_text(source + '\n' + source, encoding='utf-8')
            duplicate = {**item, 'line': 9}
            item['line'] = 3
            scan.apply_codeql_review([item, duplicate], decisions, root)
            self.assertEqual((item['review'], duplicate['review']), ('pending', 'pending'))
            path.write_text(source.replace('old()', 'changed()'), encoding='utf-8')
            scan.apply_codeql_review([item], decisions, root)
            self.assertEqual(item['review'], 'pending')


class FindingDiffTests(unittest.TestCase):
    def test_damaged_history_does_not_become_an_empty_baseline(self):
        with TemporaryDirectory() as directory:
            previous = Path(directory) / 'previous.json'
            self.assertIsNone(scan.load_previous(previous))
            for contents in ('{broken', '{}'):
                previous.write_text(contents, encoding='utf-8')
                with self.assertRaises(ValueError):
                    scan.load_previous(previous)
    def make(self, tool='vulture', path='veil/a.py', message='unused variable x'):
        return {
            'id': scan.finding_id(tool, path, message), 'tool': tool, 'tool_name': 'Tool',
            'kind': 'advice', 'rule': 'unused-code', 'path': path, 'line': 1,
            'message': message, 'source_url': 'https://example.invalid',
        }

    def tools(self, vulture='ok'):
        return [
            {'id': 'vulture', 'status': vulture},
            {'id': 'radon', 'status': 'ok'},
        ]

    def test_first_run_is_a_baseline_not_fake_changes(self):
        current = [self.make(message='one')]
        diff = scan.diff_findings(current, None, self.tools())
        self.assertEqual(diff['status'], 'baseline')
        self.assertEqual(diff['new'], [])
        self.assertEqual(diff['persisting'], [current[0]['id']])
        self.assertEqual(diff['resolved'], [])
        self.assertIn('radon', diff['not_compared'])

    def test_first_success_after_failure_establishes_the_baseline(self):
        failed = {'tools': [{'id': 'vulture', 'status': 'error', 'findings': []}]}
        current = [self.make(message='preexisting')]
        diff = scan.diff_findings(current, failed, self.tools())
        self.assertEqual(diff['status'], 'baseline')
        self.assertEqual(diff['new'], [])
        self.assertEqual(diff['persisting'], [current[0]['id']])

    def test_new_persisting_and_resolved(self):
        old = {
            'schema': 1,
            'revision': 'earlier-scan',
            'tools': [{'id': 'vulture', 'status': 'ok',
                       'findings': [self.make(message='old'), self.make(message='stays')]}],
        }
        current = [self.make(message='stays'), self.make(message='new')]
        diff = scan.diff_findings(current, old, self.tools())
        self.assertEqual(diff['status'], 'compared')
        self.assertEqual([item['message'] for item in diff['new']], ['new'])
        self.assertEqual(len(diff['persisting']), 1)
        self.assertEqual(diff['resolved'], [old['tools'][0]['findings'][0]])
        self.assertEqual(diff['previous_revision'], 'earlier-scan')

    def test_failed_vulture_does_not_resolve_previous_findings(self):
        old = {
            'schema': 1,
            'tools': [{'id': 'vulture', 'status': 'ok',
                       'findings': [self.make(message='old')]}],
        }
        diff = scan.diff_findings([], old, self.tools(vulture='error'))
        self.assertEqual(diff['new'], [])
        self.assertEqual(diff['resolved'], [])
        self.assertIn('vulture', diff['not_compared'])

    def test_recovery_compares_against_last_success(self):
        old = self.make(message='old')
        last_success = {'vulture': {'findings': [old], 'generated_at': 'before', 'revision': 'old'}}
        failed = {'schema': 1, 'tools': [{'id': 'vulture', 'status': 'error', 'findings': []}],
                  'last_success': last_success}
        failure = scan.diff_findings([], failed, self.tools(vulture='error'), last_success)
        self.assertEqual(failure['resolved'], [])
        recovered = scan.diff_findings([old], failed, self.tools(), last_success)
        self.assertEqual(recovered['new'], [])
        self.assertEqual(recovered['resolved'], [])

    def test_same_finding_at_two_lines_only_resolves_the_removed_occurrence(self):
        removed = {**self.make(), 'line': 4}
        stays = {**removed, 'line': 21}
        old = {'tools': [{'id': 'vulture', 'status': 'ok', 'findings': [removed, stays]}]}
        diff = scan.diff_findings([stays], old, self.tools())
        self.assertEqual(diff['resolved'], [removed])
        self.assertEqual(diff['persisting'], [stays['id']])
        self.assertEqual(diff['new'], [])

    def test_radon_is_never_treated_as_fixed(self):
        radon = self.make(tool='radon', path='veil/a.py', message='big complexity')
        old = {'schema': 1, 'tools': [{'findings': [radon]}]}
        diff = scan.diff_findings([], old, self.tools())
        self.assertEqual(diff['resolved'], [])

    def test_radon_summary_counts_all_results_not_just_the_ranked_list(self):
        radon = {'id': 'radon', 'status': 'ok', 'raw_count': 297,
                 'findings': [self.make(tool='radon')] * 30}
        self.assertEqual(scan.summary_for([radon])['by_kind']['advice'], 297)

    def test_missing_tool_is_not_zero_problems(self):
        missing = scan.tool_error('vulture', 'Vulture', None, 0, b'', b'')
        self.assertEqual(missing['status'], 'unavailable')
        self.assertIn('不会把未执行显示成 0', missing['note'])
        self.assertEqual(missing['findings'], [])
        summary = scan.summary_for([missing])
        self.assertIsNone(summary['by_kind']['error'])
        self.assertIsNone(summary['by_kind']['potential'])
        self.assertIsNone(summary['by_kind']['advice'])
        self.assertEqual(summary['failed_tools'], ['vulture'])


if __name__ == '__main__':
    unittest.main()
