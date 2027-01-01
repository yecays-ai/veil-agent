"""Split the existing Windows unittest discovery across independent CI runners."""

import argparse
import hashlib
import json
import sys
import unittest
from collections import defaultdict
from pathlib import Path

# Balancing only, module seconds from Windows PR runs 53043846986 and 53042385710; never a test allowlist.
WEIGHTS = {
    'test_autonomy': 44,
    'test_chat': 28,
    'test_chat_send_ui': 179,
    'test_desktop_composer_contract': 25,
    'test_event_memory': 27,
    'test_event_source_recall_424': 20,
    'test_g2_02_model_routing': 62,
    'test_host_execution': 34,
    'test_life_metrics': 38,
    'test_mcp_services': 27,
    'test_memory': 22,
    'test_memory_stage1_acceptance': 47,
    'test_memory_ui': 28,
    'test_mobile_lan': 37,
    'test_native_memory': 53,
    'test_p26_conversation_consistency': 25,
    'test_qq_companion': 31,
    'test_qq_reply_routing': 24,
    'test_qq_space': 35,
    'test_recall_budget_419': 36,
    'test_recall_entry_419': 37,
    'test_self_mcp': 22,
    'test_tools': 33,
    'test_web': 105,
}
SHARD_COUNT = 3


def flat(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flat(test)
        else:
            yield test


def fingerprint(ids):
    return hashlib.sha256(json.dumps(sorted(ids)).encode()).hexdigest()


def plan():
    loader = unittest.TestLoader()
    tests = list(flat(loader.discover('tests')))
    if not tests or loader.errors:
        raise RuntimeError('Full discovery failed: ' + '\n'.join(loader.errors))
    modules = defaultdict(list)
    for case in tests:
        modules[type(case).__module__].append(case)
    assigned = {}
    loads = [0.0] * SHARD_COUNT

    def weight(name):
        return WEIGHTS.get(name, max(1, len(modules[name]) * 0.35))

    for name in sorted(modules, key=lambda name: (-weight(name), name)):
        i = min(range(SHARD_COUNT), key=loads.__getitem__)
        assigned[name] = i
        loads[i] += weight(name)
    # Balancing chooses the runner, not a new order for existing tests.
    groups = [[] for _ in range(SHARD_COUNT)]
    for case in tests:
        groups[assigned[type(case).__module__]].append(case)
    return tests, groups


class Counted(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started = []

    def startTest(self, test):
        self.started.append(test.id())
        super().startTest(test)


def verify(directory):
    rows = [json.loads(p.read_text(encoding='utf-8')) for p in directory.glob('*/shard.json')]
    if sorted(row['shard'] for row in rows) != list(range(SHARD_COUNT)):
        raise RuntimeError('Expected exactly one result from every Windows shard')
    executed = [key for row in rows for key in row['executed']]
    digest = fingerprint(executed)
    if any(not row['success'] or row['discovery_sha256'] != digest for row in rows):
        raise RuntimeError('Windows shards failed or did not execute the complete discovery suite')
    skipped = sum(row['skipped'] for row in rows)
    print(f'Windows 3.12: {len(executed)} discovered tests accounted for; {skipped} skipped.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--shard', type=int, choices=range(SHARD_COUNT))
    modes.add_argument('--verify-dir', type=Path)
    modes.add_argument('--plan', action='store_true')
    parser.add_argument('--report', type=Path, default=Path('shard.json'))
    args = parser.parse_args()
    if args.verify_dir is not None:
        verify(args.verify_dir)
        return 0
    # Match "python -m unittest discover -s tests" when launched from scripts/.
    sys.path.insert(0, str(Path.cwd()))
    tests, groups = plan()
    all_ids = [test.id() for test in tests]
    if args.plan:
        print(f'Discovered {len(all_ids)}: {[len(group) for group in groups]}')
        return 0
    selected = groups[args.shard]
    expected = [test.id() for test in selected]
    result = unittest.TextTestRunner(verbosity=2, resultclass=Counted).run(unittest.TestSuite(selected))
    success = result.wasSuccessful() and sorted(expected) == sorted(result.started)
    args.report.write_text(json.dumps({
        'shard': args.shard, 'success': success, 'skipped': len(result.skipped),
        'executed': result.started, 'discovery_sha256': fingerprint(all_ids),
    }), encoding='utf-8')
    return 0 if success else 1


if __name__ == '__main__':
    sys.exit(main())
