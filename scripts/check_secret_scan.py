"""Scan introduced Git history without forwarding scanner output or storing reports."""

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', required=True)
    parser.add_argument('--head', required=True)
    parser.add_argument('--gitleaks', default='gitleaks')
    args = parser.parse_args()
    if not all(re.fullmatch(r'[0-9a-f]{40}', ref) for ref in (args.base, args.head)):
        parser.error('use full commit SHAs for --base and --head')
    config = Path(__file__).resolve().parents[1] / '.gitleaks.toml'
    if not config.is_file():
        print('Gitleaks policy is missing.', file=sys.stderr)
        return 2
    try:
        with tempfile.TemporaryDirectory(prefix='veil-secret-scan-') as scratch:
            ignore = Path(scratch) / '.gitleaksignore'
            ignore.touch()
            result = subprocess.run(
                [args.gitleaks, 'git', '--config', str(config),
                 '--log-opts', f'--diff-merges=first-parent {args.base}..{args.head}',
                 '--redact=100', '--ignore-gitleaks-allow', '--gitleaks-ignore-path', str(ignore),
                 '--exit-code', '42', '--no-banner', '.'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300,
            )
    except (OSError, subprocess.SubprocessError):
        print('Secret scan could not run; output withheld.', file=sys.stderr)
        return 2
    if result.returncode == 42:
        print('Potential secret or private machine path detected; details withheld.')
        return 1
    if result.returncode:
        print(f'Secret scan failed (exit {result.returncode}); output withheld.', file=sys.stderr)
        return 2
    print('Introduced commits passed the secret scan.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
