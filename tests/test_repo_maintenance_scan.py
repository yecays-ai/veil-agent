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


class ScanInputsTests(unittest.TestCase):
    def test_scan_ingests_windows_paths_and_counts_all_complexity_findings(self):
        static, = scan.vulture_findings("noise\nveil\\brain\\recall.py:109: unused variable 'activation' (100% confidence, 1 line)")
        self.assertEqual((static['path'], static['line']), ('veil/brain/recall.py', 109))
        blocks = [{'type': 'function', 'name': name, 'lineno': 1, 'endline': 8, 'complexity': c, 'rank': rank}
                  for name, c, rank in (('small', 7, 'B'), ('large', 44, 'F'), ('medium', 24, 'D'))]
        ranked, count = scan.radon_findings(json.dumps({'module.py': blocks}), limit=1)
        self.assertEqual(count, 2)
        self.assertEqual([row['symbol'] for row in ranked], ['large'])
        self.assertEqual(scan.summary_for([{'id': 'radon', 'status': 'ok', 'raw_count': count,
                                            'findings': ranked}])['by_kind']['advice'], 2)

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

    def test_failed_scan_cannot_close_a_finding_and_recovery_compares_last_success(self):
        removed = {**self.make(), 'line': 4}
        stays = {**removed, 'line': 21}
        new = self.make(message='new finding')
        previous = {'vulture': {'findings': [removed, stays], 'revision': 'earlier-scan'}}
        failed = {'tools': [{'id': 'vulture', 'status': 'error', 'findings': []}], 'last_success': previous}
        first = scan.diff_findings([removed, stays], None, self.tools())
        self.assertEqual((first['status'], first['new'], first['resolved']), ('baseline', [], []))
        failure = scan.diff_findings([], failed, self.tools(vulture='error'), previous)
        self.assertEqual(failure['resolved'], [])
        self.assertIn('vulture', failure['not_compared'])
        recovered = scan.diff_findings([stays, new], failed, self.tools(), previous)
        self.assertEqual([item['message'] for item in recovered['new']], ['new finding'])
        self.assertEqual(recovered['resolved'], [removed])
        self.assertEqual(recovered['persisting'], [stays['id']])

    def test_missing_tool_is_not_zero_problems(self):
        missing = scan.tool_error('vulture', 'Vulture', None, 0, b'', b'')
        summary = scan.summary_for([missing])
        self.assertEqual(missing['status'], 'unavailable')
        self.assertEqual(list(summary['by_kind'].values()), [None, None, None])
        self.assertEqual(summary['failed_tools'], ['vulture'])


if __name__ == '__main__':
    unittest.main()
