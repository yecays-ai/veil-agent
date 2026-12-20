"""Stop new giants and growth of existing ones against the PR base, with no mutable allowlist."""

import ast
import subprocess
import sys
from collections import defaultdict
from importlib.util import resolve_name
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

    sizes = defaultdict(list)
    for name, length in visit(ast.parse(source)):
        sizes[name].append(length)
    return sizes


def oversized(path, before, after):
    size = len(after.splitlines())
    limit = max(FILE_LIMIT, len(before.splitlines()))
    if size > limit:
        yield f"{path}: {size} lines (limit {limit})"
    if path.endswith(".py"):
        old = python_functions(before)
        for name, sizes in python_functions(after).items():
            previous = sorted(old.get(name, ()), reverse=True)
            for i, size in enumerate(sorted(sizes, reverse=True)):
                limit = max(PYTHON_FUNCTION_LIMIT, previous[i] if i < len(previous) else 0)
                if size > limit:
                    yield f"{path}:{name}: {size} lines (limit {limit})"


def ticket01_structure_violations(path, source):
    """Guard ticket-01 architectural boundaries: no Chat mixins, single processing-log owner, no vars().update."""
    tree = ast.parse(source)
    if path == "veil/core/veil_agent.py":
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "Chat":
                if node.bases:
                    yield f"{path}: Chat must not inherit mixins ({len(node.bases)} base(s))"
                if any(isinstance(sub, ast.FunctionDef) and sub.name == "_reset_turn" for sub in node.body):
                    yield f"{path}: Chat must not reintroduce _reset_turn()"
                if any(isinstance(sub, ast.FunctionDef) and sub.name in {"__getattr__", "__setattr__"} for sub in node.body):
                    yield f"{path}: Chat must not proxy turn/background attributes via __getattr__/__setattr__"
    if path not in {"veil/chat/delivery.py", "veil/chat/interactions.py"}:
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "message-processing.jsonl" in node.value:
                yield f"{path}: only veil/chat message modules may access message-processing.jsonl"
                break
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "update" and isinstance(node.func.value, ast.Call)
                and isinstance(node.func.value.func, ast.Name) and node.func.value.func.id == "vars"):
            yield f"{path}: do not mutate object state via vars(...).update(...)"
            break


def boundary_violations(path, before, after):
    """Protect the runtime entry direction and avoid new SQLite connections outside storage."""
    yield from ticket01_structure_violations(path, after)
    def imports_and_sqlite(source):
        tree = ast.parse(source)
        module = path.removesuffix(".py").replace("/", ".")
        package = module if path.endswith("/__init__.py") else module.rpartition(".")[0]
        connections = set()
        sqlite_modules = set()
        imported_entry = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for item in node.names:
                    imported_entry |= item.name == "veil.core.veil_agent"
                    if item.name in {"sqlite3", "sqlite3.dbapi2"}:
                        sqlite_modules.add(item.asname or item.name)
            elif isinstance(node, ast.ImportFrom):
                source_name = node.module or ""
                if node.level:
                    source_name = resolve_name("." * node.level + source_name, package)
                names = {item.name: item.asname or item.name for item in node.names}
                imported_entry |= (source_name == "veil.core.veil_agent"
                                   or source_name == "veil.core" and "veil_agent" in names)
                if source_name in {"sqlite3", "sqlite3.dbapi2"}:
                    if "connect" in names:
                        connections.add(names["connect"])
                    if "dbapi2" in names:
                        sqlite_modules.add(names["dbapi2"])

        def dotted(node):
            if isinstance(node, ast.Name):
                return node.id
            if isinstance(node, ast.Attribute):
                return dotted(node.value) + "." + node.attr
            return ""

        connections.update(prefix + ".connect" for prefix in sqlite_modules)
        if "sqlite3" in sqlite_modules:
            connections.add("sqlite3.dbapi2.connect")
        count = sum(isinstance(n, ast.Call) and dotted(n.func) in connections for n in ast.walk(tree))
        return imported_entry, count

    old_entry, old_count = imports_and_sqlite(before)
    new_entry, new_count = imports_and_sqlite(after)
    if new_entry and not old_entry and path != "veil/__main__.py" and not path.startswith("veil/server/"):
        yield f"{path}: new reverse dependency on veil.core.veil_agent"
    if new_count > old_count and not path.startswith("veil/brain/storage/"):
        yield f"{path}: new SQLite connect outside veil/brain/storage/ ({old_count} → {new_count})"


def main(base, head):
    paths = git("diff", "--no-renames", "--name-only", "--diff-filter=AM", "-z",
                base, head).decode("utf-8").split("\0")
    violations = []
    for path in filter(None, paths):
        parts = PurePosixPath(path).parts
        if not path.endswith((".py", ".js", ".cjs", ".mjs")) or "tests" in parts:
            continue
        if len(parts) > 1 and parts[0] not in {"veil", "desktop"}:
            continue
        old_id = subprocess.run(["git", "cat-file", "-e", f"{base}:{path}"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        before = git("show", f"{base}:{path}").decode("utf-8-sig") if old_id == 0 else ""
        after = git("show", f"{head}:{path}").decode("utf-8-sig")
        lengths = [max(map(len, source.splitlines()), default=0) for source in (before, after)]
        summary = f"{path}: max line {lengths[0]} → {lengths[1]}"
        if path.endswith(".py"):
            counts = [sum(isinstance(n, ast.stmt) for n in ast.walk(ast.parse(source)))
                      for source in (before, after)]
            summary += f", statements {counts[0]} → {counts[1]}"
        print(summary)
        violations.extend(oversized(path, before, after))
        if path.startswith('veil/') and path.endswith('.py'):
            violations.extend(boundary_violations(path, before, after))
    if violations:
        print("Architecture growth check failed. Keep the existing boundary or extract a cohesive responsibility:")
        print("\n".join(violations))
        return 1
    print("Architecture growth check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
