#!/usr/bin/env python3
"""Report Ruff diagnostics that a change introduces between two git revisions.

Only Python files added or modified by the change are inspected. Diagnostics
of the base and head file contents are compared as multisets of
(code, normalized message) pairs, so pre-existing debt in a touched file
never blocks a pull request while regressions in untouched lines still do
(for example, deleting an import that makes a later line fail with F821).

Line references embedded in messages (such as F811's "from line 12") are
normalized before comparison so that unrelated line shifts are not reported
as new issues.

Usage:
    python scripts/check_ruff_increment.py BASE [HEAD] [--repo PATH] [--ruff PATH]

Exit codes:
    0  no new diagnostics
    1  new diagnostics found
    2  the scan could not run (bad revision, not a git repository, missing
       ruff.toml, or Ruff unavailable)

The script uses only the Python standard library. Ruff runs locally in stdin
mode; no source code leaves the machine.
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
from collections import Counter
from pathlib import Path

EXIT_CLEAN = 0
EXIT_ISSUES = 1
EXIT_ERROR = 2

LINE_REFERENCE = re.compile(r"\bline\s+\d+\b")


class ScanError(Exception):
    """A condition that prevents the incremental check from running."""


def _run(command: list[str], repo: Path, stdin: bytes | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            command,
            cwd=str(repo),
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        raise ScanError(f"failed to run {command[0]!r}: {exc}") from exc


def _git(repo: Path, *args: str) -> bytes:
    result = _run(["git", "-C", str(repo), *args], repo)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
        hint = detail[-1] if detail else f"exit {result.returncode}"
        raise ScanError(f"git {args[0]} failed: {hint}")
    return result.stdout


def _verify_revision(repo: Path, revision: str) -> None:
    result = _run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}"], repo)
    if result.returncode != 0:
        raise ScanError(f"not a valid git revision: {revision}")


def _find_ruff_executable(candidate: str) -> list[str] | None:
    path = Path(candidate).expanduser()
    if path.is_file():
        return [str(path)]
    found = shutil.which(candidate)
    return [found] if found else None


def _probe_ruff(command: list[str], repo: Path) -> None:
    result = _run([*command, "--version"], repo)
    if result.returncode != 0:
        raise ScanError("the Ruff executable cannot be started")


def _resolve_ruff(explicit: str | None, repo: Path) -> list[str]:
    if explicit:
        command = _find_ruff_executable(explicit)
        if command is None:
            raise ScanError("--ruff does not point to a usable Ruff executable")
        _probe_ruff(command, repo)
        return command

    from_environment = os.environ.get("RUFF_BIN", "").strip()
    if from_environment:
        command = _find_ruff_executable(from_environment)
        if command is None:
            raise ScanError("RUFF_BIN does not point to a usable Ruff executable")
        _probe_ruff(command, repo)
        return command

    on_path = shutil.which("ruff")
    if on_path:
        return [on_path]

    module_command = [sys.executable, "-m", "ruff"]
    probe = _run([*module_command, "--version"], repo)
    if probe.returncode == 0:
        return module_command
    raise ScanError("Ruff was not found via --ruff, RUFF_BIN, PATH, or 'python -m ruff'")


def _normalize_message(message: str) -> str:
    return LINE_REFERENCE.sub("line <n>", message)


def _ruff_diagnostics(
    command: list[str], config: Path, repo: Path, relative_path: str, content: bytes
) -> list[tuple[str, str, int, str]]:
    result = _run(
        [
            *command,
            "check",
            "--no-cache",
            "--config",
            str(config),
            "--output-format=json",
            "--stdin-filename",
            relative_path,
            "-",
        ],
        repo,
        stdin=content,
    )
    if result.returncode not in (0, 1):
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
        hint = detail[-1] if detail else f"exit {result.returncode}"
        raise ScanError(f"Ruff failed while checking {relative_path}: {hint}")

    raw = result.stdout.decode("utf-8", "replace").strip()
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ScanError(f"Ruff returned unexpected output for {relative_path}: {exc}") from exc
    if not isinstance(payload, list):
        raise ScanError(f"Ruff returned unexpected output for {relative_path}")

    diagnostics = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        code = item.get("code") or "invalid-syntax"
        message = str(item.get("message", ""))
        location = item.get("location") or {}
        row = location.get("row") or 0
        diagnostics.append((str(code), _normalize_message(message), int(row), message))
    return diagnostics


def _changed_python_files(repo: Path, base: str, head: str) -> list[tuple[str, str | None, str]]:
    """Return (status, base_path, head_path) for added/modified/renamed Python files."""
    tokens = _git(repo, "diff", "-M", "--name-status", "-z", base, head).split(b"\0")
    changes: list[tuple[str, str | None, str]] = []
    index = 0
    while index < len(tokens):
        status = tokens[index].decode("utf-8", "surrogateescape")
        index += 1
        if not status:
            continue
        kind = status[:1]
        if index >= len(tokens):
            raise ScanError("unexpected output from 'git diff --name-status'")
        if kind in ("R", "C"):
            if index + 1 >= len(tokens):
                raise ScanError("unexpected output from 'git diff --name-status'")
            old_path = tokens[index].decode("utf-8", "surrogateescape")
            new_path = tokens[index + 1].decode("utf-8", "surrogateescape")
            index += 2
            if new_path.lower().endswith(".py"):
                changes.append((kind, old_path if kind == "R" else None, new_path))
            continue
        path = tokens[index].decode("utf-8", "surrogateescape")
        index += 1
        if not path.lower().endswith(".py"):
            continue
        if kind == "D":
            continue
        if kind in ("A", "M", "T"):
            changes.append((kind, None if kind == "A" else path, path))
    return changes


def _report_path(path: str) -> str:
    return path.replace(os.sep, "/")


def _new_diagnostics(
    base_diagnostics: list[tuple[str, str, int, str]],
    head_diagnostics: list[tuple[str, str, int, str]],
) -> list[tuple[str, int, str, str]]:
    remaining = Counter((code, normalized) for code, normalized, _row, _message in base_diagnostics)
    new_issues = []
    for code, normalized, row, message in head_diagnostics:
        key = (code, normalized)
        if remaining[key] > 0:
            remaining[key] -= 1
        else:
            new_issues.append((code, row, message, normalized))
    return new_issues


def _redact(message: str, repo: Path) -> str:
    variants = {str(repo), str(repo).replace(os.sep, "/"), str(repo).replace(os.sep, "\\")}
    for variant in variants:
        message = message.replace(variant, "<repo>")
    return message


def _base_config(repo: Path, revision: str, fallback: Path):
    """Prefer the Ruff config committed at BASE for both sides.

    A pull request that weakens ruff.toml would otherwise make the same rule
    disappear from both the base and head diagnostics. Using the base policy
    keeps that bypass closed. This PR itself introduces ruff.toml, so a base
    revision without one falls back to the working-tree config.
    """
    result = _run(["git", "-C", str(repo), "show", f"{revision}:ruff.toml"], repo)
    if result.returncode != 0:
        if fallback.is_file():
            return fallback, None
        raise ScanError("ruff.toml was not found at the repository root or in the base revision")
    holder = tempfile.TemporaryDirectory(prefix="veil-ruff-")
    path = Path(holder.name) / "ruff.toml"
    path.write_bytes(result.stdout)
    return path, holder


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fail when a change adds new Ruff diagnostics compared with its base revision."
    )
    parser.add_argument("base", metavar="BASE", help="base git revision (for example, the PR base sha)")
    parser.add_argument("head", metavar="HEAD", nargs="?", default="HEAD", help="head git revision (default: HEAD)")
    parser.add_argument("--repo", default=".", help="repository path (default: current directory)")
    parser.add_argument("--ruff", default=None, help="path to the Ruff executable")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    repo = Path(args.repo).expanduser().resolve()

    try:
        inside = _run(["git", "-C", str(repo), "rev-parse", "--is-inside-work-tree"], repo)
        if inside.returncode != 0:
            raise ScanError("the repository path is not a git working tree")
        _verify_revision(repo, args.base)
        _verify_revision(repo, args.head)
        config, _config_holder = _base_config(repo, args.base, repo / "ruff.toml")
        changes = _changed_python_files(repo, args.base, args.head)
        ruff = _resolve_ruff(args.ruff, repo)

        print(f"Ruff incremental check: {args.base}..{args.head}, {len(changes)} changed Python file(s)")

        new_issues: list[tuple[str, int, str, str]] = []
        for _kind, base_path, head_path in changes:
            head_content = _git(repo, "show", f"{args.head}:{head_path}")
            head_diagnostics = _ruff_diagnostics(ruff, config, repo, head_path, head_content)
            if base_path is None:
                base_diagnostics: list[tuple[str, str, int, str]] = []
            else:
                base_content = _git(repo, "show", f"{args.base}:{base_path}")
                base_diagnostics = _ruff_diagnostics(ruff, config, repo, base_path, base_content)
            for code, row, message, _normalized in _new_diagnostics(base_diagnostics, head_diagnostics):
                new_issues.append((_report_path(head_path), row, code, message))

        new_issues.sort(key=lambda issue: (issue[0], issue[1], issue[2], issue[3]))
        for path, row, code, message in new_issues:
            print(f"{path}:{row}: {code} {message}")

        if new_issues:
            print(f"Found {len(new_issues)} new Ruff issue(s) introduced by this change.")
            print("Fix them or, for a deliberate false positive, add a targeted '# noqa: <code>' with a reason.")
            return EXIT_ISSUES
        print("No new Ruff issues in changed Python files.")
        return EXIT_CLEAN
    except ScanError as exc:
        print(f"error: {_redact(str(exc), repo)}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
