#!/usr/bin/env python3
"""Fail a pull request when Gitleaks finds secrets in its commits.

GitHub secret scanning is not available for this repository, so the pull request
gate is the open-source Gitleaks CLI. The wrapper fixes the scanned range and the
command line:

    gitleaks git --log-opts BASE..HEAD --config <repo>/.gitleaks.toml --redact
                 --report-format json --report-path <private temp file> --no-banner

Secrets must never reach CI logs: --redact is always on, the JSON report lives in
a private temporary directory that is removed before exit, and only file, line
and rule id are printed. Tool failures are separated from findings: exit 0 means
clean, exit 1 means findings, exit 2 means the scan itself could not be trusted.

    python scripts/check_secret_scan.py --base origin/main
    python scripts/check_secret_scan.py --base origin/main --head HEAD --repo .
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

EXIT_CLEAN = 0
EXIT_FINDINGS = 1
EXIT_TOOL_ERROR = 2
GIT_TIMEOUT = 120
GITLEAKS_TIMEOUT = 900
REPORT_NAME = 'report.json'

_SAFE_REVISION = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9._/@{}~^:+-]*$')

# Applied to every line this program prints: even tool output must not echo a
# credential, and local absolute paths stay out of logs.
_REDACTIONS = (
    (re.compile(r'(?i)\b(?:gh[pousr]_|github_pat_|xox[baprs]-|AKIA|AIza|sk-)'
                r'[A-Za-z0-9_-]{8,}'), '[redacted]'),
    (re.compile(r'(?i)\b(authorization|api[_-]?key|access[_-]?key|token|secret|password)'
                r'\b(\s*[:=]\s*)\S+'), r'\1\2[redacted]'),
    (re.compile(r'(?i)(https?://)[^/@\s]+@'), r'\1[redacted]@'),
    (re.compile(r'(?i)\b[A-Za-z]:[\\/][^\s"\'<>|]*'), '<local-path>'),
)


class ScanError(RuntimeError):
    """Raised when the scan cannot produce a trustworthy result."""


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
    print(f'secret scan: error: {_redact(text)}', file=sys.stderr)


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


def _find_gitleaks(explicit: str | None) -> str:
    for source, candidate in (('--gitleaks', explicit), ('GITLEAKS_BIN', os.environ.get('GITLEAKS_BIN'))):
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path.is_file():
            return str(path)
        found = shutil.which(candidate)
        if found:
            return found
        raise ScanError(f'{source} does not point to an executable file')
    for name in ('gitleaks', 'gitleaks.exe'):
        found = shutil.which(name)
        if found:
            return found
    raise ScanError('gitleaks not found; install it, put it on PATH, or pass --gitleaks')


def _run(command: list[str], cwd: str | None = None, timeout: int = GIT_TIMEOUT):
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
        )
    except FileNotFoundError:
        raise ScanError(f'{command[0]} is not installed or not on PATH') from None
    except subprocess.TimeoutExpired:
        raise ScanError(f'{command[0]} timed out after {timeout} seconds') from None
    except OSError as exc:
        raise ScanError(f'cannot execute {command[0]}: {exc.__class__.__name__}') from None


def _count_commits(repo: Path, base: str, head: str) -> int:
    result = _run(['git', '-C', str(repo), 'rev-list', '--count', f'{base}..{head}'])
    if result.returncode != 0:
        raise ScanError(f'git cannot resolve {base}..{head}: {_tail(result.stderr)}')
    try:
        return int(result.stdout.strip())
    except ValueError:
        raise ScanError('git returned an unreadable commit count') from None


def _read_report(report_path: Path) -> list[tuple[str, int, str]]:
    try:
        raw = report_path.read_text(encoding='utf-8', errors='replace')
    except OSError as exc:
        raise ScanError(f'gitleaks report is missing ({exc.__class__.__name__}); result cannot be trusted') from None
    if not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        raise ScanError('gitleaks report is not valid JSON; result cannot be trusted') from None
    if data is None:
        return []
    if not isinstance(data, list):
        raise ScanError('gitleaks report has an unexpected shape; result cannot be trusted')
    findings: list[tuple[str, int, str]] = []
    for item in data:
        if not isinstance(item, dict):
            raise ScanError('gitleaks report has an unexpected shape; result cannot be trusted')
        start_line = item.get('StartLine')
        findings.append((
            str(item.get('File') or '<unknown>'),
            start_line if isinstance(start_line, int) else 0,
            str(item.get('RuleID') or '<unknown>'),
        ))
    return findings


def _scan(repo: Path, config: Path, gitleaks: str, base: str, head: str, commits: int) -> int:
    workdir = Path(tempfile.mkdtemp(prefix='veil-secret-scan-'))
    try:
        report_path = workdir / REPORT_NAME
        command = [
            gitleaks, 'git',
            '--log-opts', f'{base}..{head}',
            '--config', str(config),
            '--redact',
            '--report-format', 'json',
            '--report-path', str(report_path),
            '--no-banner',
        ]
        result = _run(command, cwd=str(repo), timeout=GITLEAKS_TIMEOUT)
        if result.returncode not in (EXIT_CLEAN, EXIT_FINDINGS):
            detail = _tail(result.stderr) or _tail(result.stdout)
            raise ScanError(f'gitleaks failed (exit {result.returncode})' + (f': {detail}' if detail else ''))
        if not report_path.is_file():
            detail = _tail(result.stderr) or _tail(result.stdout)
            if 'report path is not writable' in detail.lower():
                raise ScanError('gitleaks cannot write its report into the system temp directory; '
                                'set TMP/TEMP to a writable directory and retry')
            raise ScanError(f'gitleaks report is missing (exit {result.returncode})'
                            + (f': {detail}' if detail else ''))
        findings = _read_report(report_path)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    unique = sorted(set(findings), key=lambda item: (item[0], item[1], item[2]))
    if result.returncode == EXIT_CLEAN and not unique:
        _print(f'{base}..{head}: {commits} commit(s) scanned, no secrets found.')
        return EXIT_CLEAN
    if result.returncode == EXIT_FINDINGS and not unique:
        raise ScanError('gitleaks reported leaks but the report is empty; result cannot be trusted')
    if result.returncode == EXIT_CLEAN:
        _print('note: gitleaks exited 0 but the report contains findings; treating them as real.')
    _print(f'{base}..{head}: {len(unique)} potential sensitive finding(s); values are redacted, '
           'only file/line and rule id are printed.')
    for file_name, start_line, rule_id in unique:
        _print(f'  {file_name}:{start_line}  [{rule_id}]')
    return EXIT_FINDINGS


def _main(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(
        description='Scan pull request commits with Gitleaks (values are always redacted).')
    parser.add_argument('--base', required=True, help='base revision, e.g. origin/main')
    parser.add_argument('--head', default='HEAD', help='head revision (default: HEAD)')
    parser.add_argument('--repo', default='.', help='repository path (default: current directory)')
    parser.add_argument('--gitleaks', default=None, help='gitleaks executable (overrides GITLEAKS_BIN and PATH)')
    args = parser.parse_args(argv)

    repo = Path(args.repo).expanduser()
    if not repo.is_dir():
        raise ScanError('repository path is not a directory')
    repo = repo.resolve()
    config = repo / '.gitleaks.toml'
    if not config.is_file():
        raise ScanError('missing .gitleaks.toml in the repository root')
    for label, value in (('--base', args.base), ('--head', args.head)):
        problem = _revision_problem(value)
        if problem:
            raise ScanError(f'invalid {label}: {problem}')
    commits = _count_commits(repo, args.base, args.head)
    if commits == 0:
        # No commits means there is nothing to scan; do not require gitleaks for this.
        _print(f'{args.base}..{args.head}: 0 commits, nothing to scan.')
        return EXIT_CLEAN
    gitleaks = _find_gitleaks(args.gitleaks)
    return _scan(repo, config, gitleaks, args.base, args.head, commits)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors='replace')
        except (AttributeError, ValueError):
            pass
    try:
        return _main(argv)
    except ScanError as exc:
        _error(str(exc))
        return EXIT_TOOL_ERROR
    except KeyboardInterrupt:
        _error('interrupted')
        return EXIT_TOOL_ERROR


if __name__ == '__main__':
    raise SystemExit(main())
