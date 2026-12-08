"""Guard sensitive path names in every introduced commit, without reading payloads."""

import argparse
import re
import subprocess
import sys


FORBIDDEN = re.compile(
    r'(^|/)(?:\.env(?:\.[^/]*)?(?:/|$)|persona/[^/]+\.md$|'
    r'(?:data|logs?|memory|node_modules|\.venv)/|[^/]+\.(?:log|pem|pfx|key)$|'
    r'id_(?:rsa|ed25519)[^/]*$|cookies?(?:/|$))', re.I)
PUBLIC = re.compile(r'(?:\.env\.example|persona/[^/]+\.example\.md)\Z')
SHA = re.compile(r'[0-9a-f]{40}')


def git(*args):
    return subprocess.run(
        ['git', *args], check=True, capture_output=True, timeout=120,
    ).stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', required=True)
    parser.add_argument('--head', required=True)
    args = parser.parse_args()
    if not all(SHA.fullmatch(ref) for ref in (args.base, args.head)):
        parser.error('use full commit SHAs for --base and --head')
    try:
        rows = git('rev-list', '--parents', f'{args.base}..{args.head}').splitlines()
        findings = 0
        for row in rows:
            commit, *parents = row.decode('ascii').split()
            opts = ['--no-renames', '--diff-filter=ACMT', '--name-only', '-z']
            if parents:
                paths = git('diff', *opts, parents[0], commit, '--')
            else:
                paths = git('diff-tree', '--root', '-r', '--no-commit-id', *opts, commit)
            blocked = sum(bool(FORBIDDEN.search(path)) and not PUBLIC.fullmatch(path)
                          for path in paths.decode('utf-8', 'surrogateescape').split('\0'))
            if blocked:
                print(f'{commit[:12]}: {blocked} forbidden path(s); names withheld')
                findings += blocked
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        print('Unable to inspect introduced commits; no path result available.', file=sys.stderr)
        return 2
    if findings:
        return 1
    print(f'Checked paths in {len(rows)} introduced commit(s).')
    return 0


if __name__ == '__main__':
    sys.exit(main())
