#!/usr/bin/env python3
"""Fail a pull request that adds forbidden paths or machine-local absolute paths.

Two independent checks run over the pull request commit range BASE..HEAD:

1. Forbidden paths. The pattern mirrors FORBIDDEN_PATH in
   veil/system/maintenance.py: environment files, persona text, data/, logs,
   memory/, private keys, dependency trees. Tracked public templates
   (.env.example, persona/*.example.md) stay allowed, matching .gitignore.
   Only paths added, copied, modified or renamed into the change are judged;
   deleting a forbidden path is an improvement, not a violation.
2. Local absolute Windows paths in added lines only: the Peter-Agent checkout,
   the Administrator profile and the VEIL checkout. Fictional fixtures under
   tests/fixtures/ are exempt. Violations print path/line and rule name only,
   never the line content, because the path itself is private.

    python scripts/check_forbidden_paths.py --base origin/main
    python scripts/check_forbidden_paths.py --base origin/main --head HEAD --repo .

Exit codes: 0 clean, 1 violations, 2 the check could not run.
"""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path

EXIT_CLEAN = 0
EXIT_VIOLATION = 1
EXIT_TOOL_ERROR = 2
GIT_TIMEOUT = 300

# Verbatim copy of FORBIDDEN_PATH in veil/system/maintenance.py. Keep both in
# sync: the maintenance workflow must refuse the same paths this gate refuses.
FORBIDDEN_PATH = re.compile(
    r'(^|/)(\.env(\..*)?|persona/[^/]+\.md|data/|logs?/|memory/|.*\.(log|pem|pfx|key)|'
    r'id_(rsa|ed25519).*|cookies?|desktop/node_modules/|\.venv/|node_modules/)', re.I)

# Same tracked public-template exception as maintenance.py `_forbidden_changes`,
# and the same negative rules as .gitignore.
ALLOWED_TEMPLATE_SUFFIXES = ('.example.md', '.env.example')

# Fictional test fixtures may contain made-up machine paths by design.
FIXTURE_PREFIX = 'tests/fixtures/'

LOCAL_PATH_RULES = (
    ('local-drive-peter-agent', re.compile(r'\b[A-Za-z]:[\\/]{1,2}Peter-Agent\b', re.I)),
    ('local-file-url-peter-agent', re.compile(r'file:///?[A-Za-z]:[\\/]{1,2}Peter-Agent\b', re.I)),
    ('local-drive-users-administrator', re.compile(r'\b[A-Za-z]:[\\/]{1,2}Users[\\/]{1,2}Administrator\b', re.I)),
    ('local-drive-veil-checkout', re.compile(r'\b[A-Za-z]:[\\/]{1,2}VEIL[\\/]{1,2}veil-agent\b', re.I)),
)

_SAFE_REVISION = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9._/@{}~^:+-]*$')
_HUNK = re.compile(r'^@@ -[0-9]+(?:,[0-9]+)? \+([0-9]+)(?:,[0-9]+)? @@')

_REDACTIONS = (
    (re.compile(r'(?i)\b(?:gh[pousr]_|github_pat_|xox[baprs]-|AKIA|AIza|sk-)'
                r'[A-Za-z0-9_-]{8,}'), '[redacted]'),
    (re.compile(r'(?i)\b(authorization|api[_-]?key|access[_-]?key|token|secret|password)'
                r'\b(\s*[:=]\s*)\S+'), r'\1\2[redacted]'),
    (re.compile(r'(?i)\b[A-Za-z]:[\\/][^\s"\'<>|]*'), '<local-path>'),
)


class CheckError(RuntimeError):
    """Raised when the revision range cannot be inspected."""


def _redact(text: object, limit: int = 1200) -> str:
    value = str(text or '')
    for pattern, replacement in _REDACTIONS:
        value = pattern.sub(replacement, value)
    return value if len(value) <= limit else value[:limit] + '...'


def _tail(text: object, limit: int = 400) -> str:
    lines = [line.strip() for line in str(text or '').splitlines() if line.strip()]
    return _redact(' | '.join(lines[-3:]), limit)


def _print(text: object) -> None:
    print(_redact(text))


def _error(text: object) -> None:
    print(f'forbidden path check: error: {_redact(text)}', file=sys.stderr)


def _revision_problem(value: str) -> str:
    if not value or not value.strip():
        return 'revision is empty'
    if value.startswith('-'):
        return 'revision must not start with "-"'
    if '..' in value:
        return 'revision must not contain ".."'
    if not _SAFE_REVISION.match(value):
        return 'revision contains unsupported characters'
    return ''


def _run_git(repo: Path, arguments: list[str]) -> bytes:
    command = ['git', '-c', 'core.quotepath=false', '-C', str(repo), *arguments]
    try:
        result = subprocess.run(command, capture_output=True, timeout=GIT_TIMEOUT)
    except FileNotFoundError:
        raise CheckError('git is not installed or not on PATH') from None
    except subprocess.TimeoutExpired:
        raise CheckError(f'git timed out after {GIT_TIMEOUT} seconds') from None
    except OSError as exc:
        raise CheckError(f'cannot execute git: {exc.__class__.__name__}') from None
    if result.returncode != 0:
        detail = result.stderr.decode('utf-8', 'replace')
        raise CheckError(f'git {arguments[0]} failed (exit {result.returncode}): {_tail(detail)}')
    return result.stdout


def _decode_path(raw: bytes) -> str:
    return raw.decode('utf-8', 'surrogateescape')


def _changed_paths(repo: Path, base: str, head: str) -> list[tuple[str, str]]:
    raw = _run_git(repo, ['diff', '-M', '--name-status', '-z', base, head, '--'])
    tokens = raw.split(b'\0')
    if tokens and tokens[-1] == b'':
        tokens.pop()
    changes: list[tuple[str, str]] = []
    index = 0
    while index < len(tokens):
        status = tokens[index].decode('ascii', 'replace')
        index += 1
        if not status:
            continue
        kind = status[0]
        if kind in ('R', 'C'):
            index += 1  # old path: only the destination is judged
        if index >= len(tokens):
            raise CheckError('cannot parse git diff --name-status output')
        changes.append((kind, _decode_path(tokens[index])))
        index += 1
    return changes


def _public_template(path: str) -> bool:
    """Tracked public templates allowed by .gitignore: .env.example and persona/*.example.md."""
    if path == '.env.example':
        return True
    return path.startswith('persona/') and path.count('/') == 1 and path.endswith('.example.md')


def _forbidden_path_hits(changes: list[tuple[str, str]]) -> list[tuple[str, str]]:
    hits: set[tuple[str, str]] = set()
    for kind, path in changes:
        if kind not in ('A', 'C', 'M', 'R'):
            continue
        if _public_template(path):
            continue
        if FORBIDDEN_PATH.search(path):
            hits.add((path, 'FORBIDDEN_PATH'))
    return sorted(hits)


def _clean_header_path(value: str) -> str:
    value = value.strip()
    if value == '/dev/null':
        return ''
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        try:
            unquoted = ast.literal_eval(value)
        except (SyntaxError, ValueError):
            return value[1:-1]
        if isinstance(unquoted, str):
            return unquoted
    return value


def _added_local_path_hits(repo: Path, base: str, head: str) -> list[tuple[str, int, str]]:
    patch = _run_git(repo, [
        'diff', '-U0', '-M', '--no-color', '--no-ext-diff', '--no-textconv', '--no-prefix',
        base, head, '--',
    ])
    hits: set[tuple[str, int, str]] = set()
    current_path = ''
    new_line = 0
    in_hunk = False
    for raw_line in patch.decode('utf-8', 'surrogateescape').split('\n'):
        line = raw_line[:-1] if raw_line.endswith('\r') else raw_line
        if line.startswith('diff --git ') or line.startswith('diff --cc '):
            current_path, new_line, in_hunk = '', 0, False
            continue
        if not in_hunk:
            if line.startswith('+++ '):
                current_path = _clean_header_path(line[4:])
                continue
            header = _HUNK.match(line)
            if header:
                new_line = int(header.group(1))
                in_hunk = True
            continue
        if line.startswith('@@'):
            header = _HUNK.match(line)
            if header:
                new_line = int(header.group(1))
            continue
        if line.startswith('+'):
            content = line[1:]
            if current_path and not current_path.startswith(FIXTURE_PREFIX):
                for rule_name, pattern in LOCAL_PATH_RULES:
                    if pattern.search(content):
                        hits.add((current_path, new_line, rule_name))
            new_line += 1
        elif line.startswith(' '):
            new_line += 1
    return sorted(hits)


def _main(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(
        description='Reject added forbidden paths and machine-local absolute paths.')
    parser.add_argument('--base', required=True, help='base revision, e.g. origin/main')
    parser.add_argument('--head', default='HEAD', help='head revision (default: HEAD)')
    parser.add_argument('--repo', default='.', help='repository path (default: current directory)')
    args = parser.parse_args(argv)

    repo = Path(args.repo).expanduser()
    if not repo.is_dir():
        raise CheckError('repository path is not a directory')
    repo = repo.resolve()
    for label, value in (('--base', args.base), ('--head', args.head)):
        problem = _revision_problem(value)
        if problem:
            raise CheckError(f'invalid {label}: {problem}')

    changes = _changed_paths(repo, args.base, args.head)
    forbidden = _forbidden_path_hits(changes)
    local_paths = _added_local_path_hits(repo, args.base, args.head)
    _print(f'{args.base}..{args.head}: {len(changes)} changed path(s) checked.')
    if not forbidden and not local_paths:
        _print('no forbidden path or local absolute path was added.')
        return EXIT_CLEAN
    if forbidden:
        _print(f'forbidden path(s): {len(forbidden)}')
        for path, rule in forbidden:
            _print(f'  {path}  [{rule}]')
    if local_paths:
        _print(f'local absolute path(s) in added lines: {len(local_paths)}')
        for path, line, rule in local_paths:
            _print(f'  {path}:{line}  [{rule}]')
    _print('remove these paths or lines; private data never belongs in the repository.')
    return EXIT_VIOLATION


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors='replace')
        except (AttributeError, ValueError):
            pass
    try:
        return _main(argv)
    except CheckError as exc:
        _error(str(exc))
        return EXIT_TOOL_ERROR
    except KeyboardInterrupt:
        _error('interrupted')
        return EXIT_TOOL_ERROR


if __name__ == '__main__':
    raise SystemExit(main())
