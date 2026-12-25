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
    if path == "veil/chat/delivery.py":
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "background_turn":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Assign):
                        for target in sub.targets:
                            for attr in ast.walk(target):
                                if (isinstance(attr, ast.Attribute) and attr.attr in {"output", "approval"}
                                        and isinstance(attr.value, ast.Name) and attr.value.id == "chat"):
                                    yield f"{path}:{sub.lineno}: background_turn must not replace chat.{attr.attr}"
            if isinstance(node, ast.Constant) and node.value in {"turn_memory_refs", "turn_memory_kinds"}:
                yield f"{path}:{node.lineno}: legacy {node.value} fallback must stay retired"
    if path == "veil/chat/tool_turn.py":
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and node.attr == "chat"
                    and isinstance(node.value, ast.Name) and node.value.id == "initial"):
                yield f"{path}:{node.lineno}: ToolTurn must not read full Chat via initial.chat"
    if path == "veil/server/web_agent.py":
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "Hub":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Assign):
                        for target in sub.targets:
                            if (isinstance(target, ast.Attribute) and target.attr == "background_provider"):
                                yield f"{path}:{sub.lineno}: Hub must not mutate chat.cfg.background_provider directly"
            if isinstance(node, ast.FunctionDef) and node.name == "serve_chat":
                for sub in ast.walk(node):
                    if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "setattr"
                            and sub.args and isinstance(sub.args[0], ast.Name) and sub.args[0].id == "chat"):
                        yield f"{path}:{sub.lineno}: serve_chat must wire hooks explicitly instead of setattr(chat, ...)"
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


def ticket02_structure_violations(path, tree):
    """Check explicit production boundaries; dynamic permission and recovery stay in behavior tests."""
    modules = {}
    assignments = {}
    nodes = list(ast.walk(tree))
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}

    def scope(node):
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                break
        return node

    package = path.removesuffix(".py").replace("/", ".").rpartition(".")[0]
    for node in nodes:
        if isinstance(node, ast.Import):
            modules.update((x.asname or x.name.split(".")[0], x.name if x.asname else x.name.split(".")[0])
                           for x in node.names)
        elif isinstance(node, ast.ImportFrom):
            origin = resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
            modules.update((x.asname or x.name, f"{origin}.{x.name}") for x in node.names)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments.setdefault((scope(node), target.id), []).append(node.value)

    def symbol(node):
        if isinstance(node, ast.Name):
            return modules.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{symbol(node.value)}.{node.attr}"
        return ""

    def ledger_names(expr, seen=frozenset()):
        for part in ast.walk(expr):
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                yield part.value.replace(chr(92), "/").rsplit("/", 1)[-1]
            elif isinstance(part, ast.Name) and part.id not in seen:
                nearest = scope(part)
                values = assignments.get((nearest, part.id), ())
                if not values and nearest is not tree:
                    values = assignments.get((tree, part.id), ())
                for value in values:
                    yield from ledger_names(value, seen | {part.id})

    if path == "veil/core/veil_agent.py":
        chat = next((item for item in tree.body if isinstance(item, ast.ClassDef) and item.name == "Chat"), None)
        if chat:
            assembly = {"veil.tools.tools_agent." + name for name in ("FilesystemTools", "mount_tools", "open_tool_services")}
            for expr in ast.walk(chat):
                if isinstance(expr, (ast.Name, ast.Attribute)) and symbol(expr) in assembly:
                    yield f"{path}:{expr.lineno}: assemble the tool directory before constructing Chat"

    # Search may join evidence supplied by its owner, never write or adjudicate operations.
    owners = {"tools.jsonl": "veil/tools/tool_facts.py", "costs.jsonl": "veil/core/budget.py"}
    search = path == "veil/chat/chat_search.py"
    for node in nodes:
        if isinstance(node, ast.ClassDef) and (path.startswith("veil/tools/") or path in {
                "veil/core/budget.py", "veil/core/model_routing.py", "veil/core/model_settings.py",
                "veil/brain/memory_native.py"}):
            if any(isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and item.name in {"__getattr__", "__setattr__"} for item in node.body):
                yield f"{path}: {node.name} must not proxy attributes"
        if not isinstance(node, ast.Call):
            continue
        name = symbol(node.func)
        if (name in {"getattr", "builtins.getattr"} and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant) and node.args[1].value == "files"):
            yield f"{path}:{node.lineno}: pass the file capability explicitly"
        if search and name in {"veil.tools.tool_facts.append_tool_receipt", "veil.tools.tool_facts.record_tool_activity"}:
            yield f"{path}:{node.lineno}: search must not modify operation facts"
        if isinstance(node.func, ast.Attribute) and node.func.attr == "append" and len(node.args) >= 2:
            target = node.args[0]  # JsonlStore.append(path, row)
        elif name.rsplit(".", 1)[-1] == "open":
            builtin = name in {"open", "builtins.open", "io.open"}
            args = node.args[1:] if builtin else node.args
            mode = next((kw.value for kw in node.keywords if kw.arg == "mode"), args[0] if args else None)
            if not (isinstance(mode, ast.Constant) and isinstance(mode.value, str) and "a" in mode.value):
                continue
            if builtin and node.args:
                target = node.args[0]
            elif not builtin and isinstance(node.func, ast.Attribute):
                target = node.func.value  # Path.open("a")
            else:
                continue
        else:
            continue
        for ledger in set(ledger_names(target)) & owners.keys():
            if path != owners[ledger]:
                yield f"{path}:{node.lineno}: {owners[ledger]} owns {ledger} appends"


_STORAGE_FORBIDDEN_PREFIXES = (
    "veil.brain.recall",
    "veil.brain.learned_",
    "veil.brain.brain_p4_api",
    "veil.brain.brain_health",
    "veil.brain.brain_growth",
    "veil.brain.event_",
    "veil.brain.experience_memory",
    "veil.brain.recent_experiences",
    "veil.brain.memory_agent",
    "veil.brain.memory_native",
    "veil.brain.memory_lookup",
    "veil.brain.dream_profile",
    "veil.brain.profile_maintenance",
    "veil.brain.cognitive_consolidation",
    "veil.brain.consolidation_state",
    "veil.server",
    "veil.core.veil_agent",
)

_CORE_BRAIN_CLASSES = frozenset({
    "Memory", "BrainAuthority", "BrainRead", "EventMemory", "EventStory",
    "LearnedContext", "ExperienceMemory", "MemoryLookup", "BrainIndex",
})


def _imported_modules(path, source):
    """Yield every resolved module target imported at top-level or inside functions."""
    tree = ast.parse(source)
    module = path.removesuffix(".py").replace("/", ".")
    package = module if path.endswith("/__init__.py") else module.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                yield item.name
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = resolve_name("." * node.level + base, package)
            if base:
                yield base
            for item in node.names:
                if item.name != "*":
                    yield f"{base}.{item.name}" if base else item.name


def ticket03_memory_violations(path, source):
    """Guard ticket-03 memory boundaries: pure storage DAG, zero SQL in brain_p4_api, no brain proxies/mixins."""
    tree = ast.parse(source)
    if path.startswith("veil/brain/storage/"):
        seen = set()
        for target in _imported_modules(path, source):
            if any(target == p or target.startswith(p + ".") or (p.endswith("_") and target.startswith(p))
                   for p in _STORAGE_FORBIDDEN_PREFIXES):
                if target not in seen:
                    seen.add(target)
                    yield f"{path}: storage must not depend on {target}"
    if path == "veil/brain/brain_p4_api.py":
        for target in _imported_modules(path, source):
            if target in {"sqlite3", "sqlite3.dbapi2"} or target.startswith("sqlite3."):
                yield f"{path}: management API must not import sqlite3 directly"
                break
    if path.startswith("veil/brain/"):
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name in _CORE_BRAIN_CLASSES:
                if node.name == "Memory" and node.bases:
                    yield f"{path}: Memory must not inherit mixins ({len(node.bases)} base(s))"
                if any(isinstance(sub, ast.FunctionDef) and sub.name in {"__getattr__", "__setattr__"}
                       for sub in node.body):
                    yield f"{path}: {node.name} must not proxy attributes via __getattr__/__setattr__"


def storage_cycle_violations(storage_sources):
    """Detect any internal import cycle (top-level or in-function) inside veil/brain/storage/."""
    mod_to_path = {}
    for path in sorted(storage_sources):
        if not path.startswith("veil/brain/storage/") or not path.endswith(".py"):
            continue
        mod = path.removesuffix(".py").replace("/", ".")
        if mod.endswith(".__init__"):
            mod = mod.removesuffix(".__init__")
        mod_to_path[mod] = path
    edges = {m: set() for m in mod_to_path}
    for mod, path in mod_to_path.items():
        for target in _imported_modules(path, storage_sources[path]):
            probe = target
            while probe:
                if probe in mod_to_path:
                    edges[mod].add(probe)
                    break
                probe = probe.rpartition(".")[0]
    index_c = [0]
    stack, on_stack, indices, low, sccs = [], set(), {}, {}, []

    def strongconnect(v):
        indices[v] = low[v] = index_c[0]
        index_c[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(edges[v]):
            if w not in indices:
                strongconnect(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], indices[w])
        if low[v] == indices[v]:
            comp = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1 or v in edges[v]:
                sccs.append(sorted(comp))

    for mod in sorted(mod_to_path):
        if mod not in indices:
            strongconnect(mod)
    for comp in sccs:
        yield f"veil/brain/storage: internal import cycle detected: {' <-> '.join(comp)}"


def boundary_violations(path, before, after):
    """Protect the runtime entry direction and avoid new SQLite connections outside storage."""
    yield from ticket01_structure_violations(path, after)
    yield from ticket02_structure_violations(path, ast.parse(after))
    yield from ticket03_memory_violations(path, after)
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
    # The independent bookkeeping database has one domain-owned connection, not access to Brain storage.
    limit = max(old_count, 1) if path == "veil/life/bookkeeping.py" else old_count
    if new_count > limit and not path.startswith("veil/brain/storage/"):
        yield f"{path}: new SQLite connect outside veil/brain/storage/ ({old_count} → {new_count})"


def main(base, head):
    paths = git("diff", "--no-renames", "--name-only", "--diff-filter=AM", "-z",
                base, head).decode("utf-8").split("\0")
    violations = []
    for path in filter(None, paths):
        parts = PurePosixPath(path).parts
        if not path.endswith((".py", ".js", ".cjs", ".mjs", ".jsx", ".ts", ".tsx", ".css")) or "tests" in parts:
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
    if any(p.startswith("veil/brain/storage/") and p.endswith(".py") for p in paths):
        storage_paths = git("ls-tree", "-r", "--name-only", "-z", head, "--",
                            "veil/brain/storage").decode("utf-8").split("\0")
        storage_sources = {
            p: git("show", f"{head}:{p}").decode("utf-8-sig")
            for p in storage_paths if p.endswith(".py")
        }
        violations.extend(storage_cycle_violations(storage_sources))
    if violations:
        print("Architecture growth check failed. Keep the existing boundary or extract a cohesive responsibility:")
        print("\n".join(violations))
        return 1
    print("Architecture growth check passed.")
    return 0


def check_worktree(base, root=None):
    """Compare Git `base` against real working-tree files (including untracked, modified, and deleted files)."""
    from pathlib import Path

    repo = Path(root).resolve() if root else Path(__file__).resolve().parent.parent
    changed = git("-C", str(repo), "diff", "--no-renames", "--name-only", "--diff-filter=AM", "-z", base).decode("utf-8").split("\0")
    untracked = git("-C", str(repo), "ls-files", "--others", "--exclude-standard", "-z").decode("utf-8").split("\0")
    deleted = git("-C", str(repo), "diff", "--no-renames", "--name-only", "--diff-filter=D", "-z", base).decode("utf-8").split("\0")
    paths = sorted({p for p in (*changed, *untracked) if p})
    violations = []
    scanned = 0
    for path in paths:
        parts = PurePosixPath(path).parts
        if not path.endswith((".py", ".js", ".cjs", ".mjs", ".jsx", ".ts", ".tsx", ".css")) or "tests" in parts:
            continue
        if len(parts) > 1 and parts[0] not in {"veil", "desktop"}:
            continue
        file_path = repo / path
        if not file_path.is_file():
            continue
        scanned += 1
        old_id = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{base}:{path}"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        before = git("-C", str(repo), "show", f"{base}:{path}").decode("utf-8-sig") if old_id == 0 else ""
        after = file_path.read_text(encoding="utf-8-sig")
        violations.extend(oversized(path, before, after))
        if path.startswith("veil/") and path.endswith(".py"):
            violations.extend(boundary_violations(path, before, after))
    storage_dir = repo / "veil" / "brain" / "storage"
    if storage_dir.is_dir():
        storage_sources = {
            p.relative_to(repo).as_posix(): p.read_text(encoding="utf-8-sig")
            for p in sorted(storage_dir.rglob("*.py"))
        }
        violations.extend(storage_cycle_violations(storage_sources))
    return violations, {"scanned": scanned, "changed_or_added": len(paths), "deleted": len([d for d in deleted if d])}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[2] == "--worktree":
        errs, stats = check_worktree(sys.argv[1])
        print(f"Worktree architecture scan: {stats}")
        if errs:
            print("\n".join(errs))
            sys.exit(1)
        print("Worktree architecture check passed.")
        sys.exit(0)
    sys.exit(main(*sys.argv[1:]))
