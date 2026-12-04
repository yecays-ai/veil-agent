"""Stop new giants and growth of existing ones against the PR base, with no mutable allowlist."""

import ast
import subprocess
import sys
from pathlib import PurePosixPath


FILE_LIMIT = 1200
PYTHON_FUNCTION_LIMIT = 250


def git(*args):
    return subprocess.check_output(["git", *args])


def python_functions(source):
    def visit(node, prefix=()):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                key = (*prefix, child.name)
                if not isinstance(child, ast.ClassDef):
                    yield ".".join(key), child.end_lineno - child.lineno + 1
                yield from visit(child, key)
            else:
                yield from visit(child, prefix)

    counts = {}
    for name, length in visit(ast.parse(source)):
        counts[name] = max(counts.get(name, 0), length)
    return counts


def oversized(path, before, after):
    size = len(after.splitlines())
    limit = max(FILE_LIMIT, len(before.splitlines()))
    if size > limit:
        yield f"{path}: {size} lines (limit {limit})"
    if path.endswith(".py"):
        old = python_functions(before)
        for name, size in python_functions(after).items():
            limit = max(PYTHON_FUNCTION_LIMIT, old.get(name, 0))
            if size > limit:
                yield f"{path}:{name}: {size} lines (limit {limit})"


def main(base, head):
    paths = git("diff", "--no-renames", "--name-only", "--diff-filter=AM", "-z",
                base, head, "--", "veil", "desktop").decode("utf-8").split("\0")
    violations = []
    for path in filter(None, paths):
        parts = PurePosixPath(path).parts
        if not path.endswith((".py", ".js", ".cjs", ".mjs")) or "tests" in parts:
            continue
        old_id = subprocess.run(["git", "cat-file", "-e", f"{base}:{path}"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        before = git("show", f"{base}:{path}").decode("utf-8-sig") if old_id == 0 else ""
        after = git("show", f"{head}:{path}").decode("utf-8-sig")
        violations.extend(oversized(path, before, after))
    if violations:
        print("Architecture growth check failed. Keep the existing boundary or extract a cohesive responsibility:")
        print("\n".join(violations))
        return 1
    print("Architecture growth check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
