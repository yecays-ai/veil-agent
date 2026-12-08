"""Deterministic repository governance guards for VEIL.

Hard boundaries confirmed by the G5 and G3 audits, checked without a new framework:
1. veil.core.veil_agent may only be imported by veil.server.* and veil.__main__.
2. The top-level import graph of veil/ has zero strongly connected cycles.
3. sqlite3.connect outside veil/brain/storage/ may only shrink (hardcoded baseline below).
4. veil/prompts/defaults/ never hardcodes the role or user name.
5. Retired modules must not come back.
6. Every /api/* route called from desktop/*.js exists in desktop/main.cjs and in the
   backend route tables (veil/server/http_routes.py, local_http.py, web_agent.py).

Stdlib only, no mutable allowlist for the boundary checks.
"""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
VEIL = REPO / "veil"

RETIRED_MODULES = (
    "experience_provider",
    "memory_weights",
    "profile_notes",
    "event_migration",
    "codex_watch",
    "qq_channel",
    "email_channel",
    "away_bridge",
)

# G5 outcome: direct sqlite3.connect calls outside veil/brain/storage/ are down to these
# four files. This ratchet may only shrink; add no new file or call site.
EXTERNAL_SQLITE_BASELINE = {
    "veil/brain/learned_evidence.py": 1,
    "veil/brain/memory_agent.py": 2,
    "veil/brain/recall/brain_retrieval.py": 1,
    "veil/brain/recall/recall_relevance.py": 1,
}

VEIL_AGENT_MODULE = "veil.core.veil_agent"
ROLE_NAMES = {"Peter", "Lan"}
ROUTE_PATTERN = re.compile("/api/[A-Za-z0-9_./-]*")

ROUTE_TABLES = (
    "veil/server/http_routes.py",
    "veil/server/local_http.py",
    "veil/server/web_agent.py",
)


def git(*args):
    return subprocess.check_output(["git", "-C", str(REPO), *args])


def repository_python():
    """Yield (relative path, path) for every Python file that ships with the repo."""
    for path in sorted(VEIL.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        yield path.relative_to(REPO).as_posix(), path
    for path in sorted(REPO.glob("*.py")):
        yield path.name, path


def read(rel):
    return (REPO / rel).read_text(encoding="utf-8-sig")


def module_map():
    modules = {}
    for path in sorted(VEIL.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(REPO).as_posix()
        name = rel[:-3].replace("/", ".")
        if name.endswith(".__init__"):
            name = name[: -len(".__init__")]
        modules[name] = rel
    return modules


def is_main_guard(node):
    """True for an if __name__ == "__main__": block, whose body is not import-time code."""
    test = getattr(node, "test", None)
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq):
        return False
    values = []
    for side in (test.left, test.comparators[0]):
        if isinstance(side, ast.Name):
            values.append(side.id)
        elif isinstance(side, ast.Constant) and isinstance(side.value, str):
            values.append(side.value)
    return sorted(values) == ["__main__", "__name__"]


def imports(tree):
    """Return (import node, is_top_level) for every import in a module."""
    found = []

    def walk(node, top):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                found.append((child, top))
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                walk(child, False)
            elif isinstance(child, ast.If) and is_main_guard(child):
                walk(child, False)
            else:
                walk(child, top)

    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            found.append((stmt, True))
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            walk(stmt, False)
        elif isinstance(stmt, ast.If) and is_main_guard(stmt):
            walk(stmt, False)
        else:
            walk(stmt, True)
    return found


def resolve(node, module, modules, is_package):
    """Resolve an import node to the set of veil modules it loads."""
    targets = set()
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name in modules:
                targets.add(alias.name)
        return targets
    if node.level:
        package_parts = module.split(".") if is_package else module.split(".")[:-1]
        if node.level > 1:
            package_parts = package_parts[: -(node.level - 1)]
        base_parts = package_parts + ([node.module] if node.module else [])
    else:
        base_parts = (node.module or "").split(".")
    base = ".".join(part for part in base_parts if part)
    for alias in node.names:
        candidate = (base + "." + alias.name) if base else alias.name
        if candidate in modules:
            targets.add(candidate)
        elif base in modules:
            targets.add(base)
    return targets


def strongly_connected(graph):
    """Tarjan SCC (iterative-friendly order; recursion is fine for ~150 modules)."""
    sys.setrecursionlimit(10000)
    index = 0
    indices = {}
    low = {}
    stack = []
    on_stack = set()
    components = []

    def visit(node):
        nonlocal index
        indices[node] = low[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for child in sorted(graph.get(node, ())):
            if child not in indices:
                visit(child)
                low[node] = min(low[node], low[child])
            elif child in on_stack:
                low[node] = min(low[node], indices[child])
        if low[node] == indices[node]:
            component = []
            while True:
                child = stack.pop()
                on_stack.discard(child)
                component.append(child)
                if child == node:
                    break
            components.append(component)

    for node in sorted(graph):
        if node not in indices:
            visit(node)
    return components


def cycles(graph):
    return [
        sorted(component)
        for component in strongly_connected(graph)
        if len(component) > 1 or component[0] in graph.get(component[0], ())
    ]


def veil_agent_violations(modules):
    violations = []
    for name, rel in modules.items():
        tree = ast.parse(read(rel))
        is_package = rel.endswith("/__init__.py")
        for node, _ in imports(tree):
            if VEIL_AGENT_MODULE in resolve(node, name, modules, is_package):
                allowed = name == "veil.__main__" or name == "veil.server" or name.startswith("veil.server.")
                if not allowed:
                    violations.append(
                        f"{rel}:{node.lineno}: imports {VEIL_AGENT_MODULE} outside veil.server.* / veil.__main__"
                    )
    return violations


def top_level_cycles(modules):
    graph = {}
    for name, rel in modules.items():
        tree = ast.parse(read(rel))
        is_package = rel.endswith("/__init__.py")
        edges = set()
        for node, top in imports(tree):
            if top:
                edges.update(resolve(node, name, modules, is_package))
        graph[name] = edges
    return cycles(graph)


def external_sqlite(modules):
    call_sites = defaultdict(int)
    for rel in modules.values():
        if rel.startswith("veil/brain/storage/"):
            continue
        tree = ast.parse(read(rel))
        module_aliases = {"sqlite3"}
        connect_aliases = set()
        for node, _ in imports(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "sqlite3" and alias.asname:
                        module_aliases.add(alias.asname)
            elif isinstance(node, ast.ImportFrom) and node.module == "sqlite3":
                for alias in node.names:
                    if alias.name == "connect":
                        connect_aliases.add(alias.asname or "connect")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "connect":
                owner = func.value
                if isinstance(owner, ast.Name) and owner.id in module_aliases:
                    call_sites[rel] += 1
            elif isinstance(func, ast.Name) and func.id in connect_aliases:
                call_sites[rel] += 1
    return call_sites


def prompt_name_violations():
    violations = []
    defaults = VEIL / "prompts" / "defaults"
    for path in sorted(defaults.rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in re.finditer("[A-Za-z]+", text):
            if match.group(0) in ROLE_NAMES:
                rel = path.relative_to(REPO).as_posix()
                violations.append(f"{rel}: hardcodes role/user name {match.group(0)}")
    return violations


def retired_violations():
    violations = []
    for rel, path in repository_python():
        if Path(rel).stem in RETIRED_MODULES:
            violations.append(f"{rel}: retired module file reintroduced")
        if not rel.startswith("veil/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node, _ in imports(tree):
            dotted = []
            if isinstance(node, ast.Import):
                dotted = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                dotted = [node.module or ""]
                dotted += [(node.module or "") + "." + alias.name for alias in node.names]
            for name in dotted:
                hit = next((part for part in name.split(".") if part in RETIRED_MODULES), None)
                if hit:
                    violations.append(f"{rel}:{node.lineno}: imports retired module {hit}")
    return violations


def route_base(value):
    return value.split("?")[0].rstrip("/.")


def js_routes(path):
    return {route_base(match.group(0)) for match in ROUTE_PATTERN.finditer(path.read_text(encoding="utf-8-sig"))}


def starts_with_literals(source):
    prefixes = set()
    for chunk in source.split("startsWith(")[1:]:
        chunk = chunk.lstrip()
        if not chunk or chunk[0] not in "\"'`":
            continue
        quote = chunk[0]
        end = chunk.find(quote, 1)
        if end < 0:
            continue
        value = chunk[1:end]
        if value.startswith("/api/"):
            prefixes.add(value)
    return prefixes


def backend_routes():
    exact = set()
    prefixes = set()
    for rel in ROUTE_TABLES:
        source = read(rel)
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value.startswith("/api/"):
                    exact.add(route_base(node.value))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "startswith" and node.args:
                    arg = node.args[0]
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        if arg.value.startswith("/api/"):
                            prefixes.add(arg.value)
    return exact, prefixes


def prefix_matches(route, prefix):
    """Match a route against an allowlist prefix, keeping a path-segment boundary."""
    base = prefix.split("?")[0]
    if base.endswith(("/", "-")):
        return route.startswith(base)
    return route == base or route.startswith(base.rstrip("/") + "/")


def route_violations():
    renderer = {}
    for path in sorted((REPO / "desktop").glob("*.js")):
        for route in js_routes(path):
            renderer.setdefault(route, set()).add(path.name)
    main_source = (REPO / "desktop" / "main.cjs").read_text(encoding="utf-8-sig")
    start = main_source.find("const MEMORY_POSTS")
    end = main_source.find("ipcMain.handle('chat:request'", start)
    if start < 0 or end <= start:
        return ["cannot locate the allowedChatRequest whitelist in desktop/main.cjs"], (0, 0, 0)
    whitelist = main_source[start:end]
    main_exact = {route_base(match.group(0)) for match in ROUTE_PATTERN.finditer(whitelist)}
    main_prefixes = starts_with_literals(whitelist)
    backend_exact, backend_prefixes = backend_routes()
    violations = []
    for route in sorted(renderer):
        files = ", ".join(sorted(renderer[route]))
        if route == "/api":
            violations.append(f"dynamic /api/* call cannot be verified statically (called from {files})")
            continue
        if route not in main_exact and not any(prefix_matches(route, prefix) for prefix in main_prefixes):
            violations.append(f"desktop/main.cjs does not allow {route} (called from {files})")
        if route not in backend_exact and not any(prefix_matches(route, prefix) for prefix in backend_prefixes):
            violations.append(f"backend has no route for {route} (called from {files})")
    counts = (len(renderer), len(main_exact), len(backend_exact))
    return violations, counts


def main():
    modules = module_map()
    failures = []
    checks = []

    agent_imports = veil_agent_violations(modules)
    failures.extend(f"[veil-agent-import] {item}" for item in agent_imports)
    checks.append("veil-agent-import")

    cycles_found = top_level_cycles(modules)
    for component in cycles_found:
        failures.append("[top-level-scc] import cycle: " + " -> ".join(component))
    checks.append("top-level-scc")

    sqlite_sites = external_sqlite(modules)
    for rel in sorted(sqlite_sites):
        allowed = EXTERNAL_SQLITE_BASELINE.get(rel, 0)
        if allowed == 0:
            failures.append(f"[external-sqlite] new file outside veil/brain/storage/: {rel}")
        elif sqlite_sites[rel] > allowed:
            failures.append(
                f"[external-sqlite] {rel}: {sqlite_sites[rel]} call sites (ratchet limit {allowed})"
            )
    checks.append("external-sqlite")

    prompt_issues = prompt_name_violations()
    failures.extend(f"[prompt-defaults] {item}" for item in prompt_issues)
    checks.append("prompt-defaults")

    retired = retired_violations()
    failures.extend(f"[retired-modules] {item}" for item in retired)
    checks.append("retired-modules")

    route_issues, route_counts = route_violations()
    failures.extend(f"[route-contract] {item}" for item in route_issues)
    checks.append("route-contract")

    if failures:
        print(f"Repository governance check failed ({len(failures)} violation(s)):")
        print("\n".join(failures))
        return 1
    print(
        "Repository governance check passed: "
        f"{len(modules)} veil modules, "
        f"{route_counts[0]} desktop routes checked against "
        f"{route_counts[1]} main.cjs entries and {route_counts[2]} backend routes; "
        "checks: " + ", ".join(checks)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())