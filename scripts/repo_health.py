#!/usr/bin/env python3
"""Deterministic, read-only VEIL repository health report with optional baseline comparison.

Parses tracked sources, optionally runs Ruff, prints Markdown on stdout and writes only the
optional --out JSON snapshot. No network, no model calls, standard library only (Ruff is an
optional external command). Comparison ignores generated_at/commit; issues carry stable
identity keys instead of line numbers. Ruff debt covers veil/+tests/+scripts/, architecture
covers veil/, and CSS / dead routes / skipped tests are trend observations only.
"""

from __future__ import annotations

import argparse, ast, json, os, re, shutil, subprocess, sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

SCHEMA, VERSION = "veil-repo-health", 1
FILE_LIMIT, FUNC_LIMIT = 1200, 250
CODE_SUFFIXES = (".py", ".js", ".cjs", ".mjs")
BIG_ROOTS = ("veil", "desktop")
RUFF_DIRS, RUFF_CONFIG = ("veil", "tests", "scripts"), "ruff.toml"
TARGET = "veil.core.veil_agent"
ALLOWED_EXACT, ALLOWED_PREFIX = ("veil.__main__",), ("veil.server.",)
STORAGE_PREFIX, CSS_ROOT = "veil/brain/storage/", "desktop"
ROUTE_FILES = ("veil/server/http_routes.py", "veil/server/local_http.py", "veil/server/web_agent.py")
ROUTE_RE = re.compile(r"(?<![A-Za-z0-9_.{$}-])/api/[A-Za-z0-9_./:{}$<>@~%-]*")
IMPORTANT_RE = re.compile(r"!\s*important", re.IGNORECASE)
METRICS = (
    ("loc_veil_py", "veil/ 代码行数（.py）"), ("loc_desktop_js", "desktop/ 代码行数（.js/.cjs）"),
    ("loc_tests_py", "tests/ 代码行数（.py）"), ("big_files", "超大文件数（> 1200 行）"),
    ("big_functions", "超大函数数（> 250 行）"), ("reverse_import_violations", "veil_agent 反向导入违规数"),
    ("reverse_import_modules", "导入 veil.core.veil_agent 的模块数"),
    ("sqlite_outside_storage_files", "storage 外 sqlite3.connect 文件数"),
    ("sqlite_outside_storage_calls", "storage 外 sqlite3.connect 调用点"),
    ("top_level_scc", "顶层导入 SCC 数"), ("lazy_scc", "延迟导入 SCC 数"),
    ("ruff_total", "Ruff 存量诊断数"), ("silent_exception", "静默 except 数"),
    ("css_files", "CSS 文件数"), ("css_important", "!important 次数"),
    ("private_attr", "跨对象私有属性访问数"), ("dead_routes", "死路由数"), ("skipped_tests", "跳过测试数"),
)
CATEGORIES = (
    ("big_file", "大文件（> 1200 行）"), ("big_function", "大函数（> 250 行）"),
    ("reverse_import", "veil_agent 反向导入违规"), ("sqlite_connect", "storage 外 sqlite3.connect"),
    ("ruff", "Ruff 诊断"), ("dead_route", "死路由"), ("skipped_test", "跳过测试"),
    ("silent_exception", "静默 except"), ("private_attr", "跨对象私有属性"),
)
JSON_ONLY = ("ruff", "silent_exception", "private_attr")
FOOTER = ["", "## 趋势观察（不阻断 PR）", "",
          "- CSS 文件数与 `!important`、跨对象私有属性、静默 `except` 只观察、不阻断 PR。",
          "- 死路由与跳过测试同为观察项；阻断红线只有顶层导入 SCC > 0 与 veil_agent 反向导入违规 > 0。",
          "- Ruff 存量只统计趋势；PR 增量门禁由独立检查脚本负责。", "", "## 口径", "",
          f"- 快照 schema `{SCHEMA}` v{VERSION}；issue 身份键含同键出现序号（#2/#3...），类别计数与指标一致；对比忽略 generated_at/commit。",
          "- 顶层 SCC 用模块级导入图；延迟导入 SCC 为并入函数内导入后新增的环；计数口径 size>1 或自环（模块自引用与包-直接子模块结构边不计）。",
          f"- 大文件/大函数阈值 {FILE_LIMIT}/{FUNC_LIMIT} 行，扫描范围同 tests/check_architecture_growth.py（不含 tests/）；Ruff 指标按原始诊断条数统计。"]
def git(repo, *args):
    try:
        proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.decode("utf-8", "replace") if proc.returncode == 0 else None
def tracked(repo):
    output = git(repo, "ls-files", "-z")
    if output:
        items = sorted({item.replace("\\", "/") for item in output.split("\0") if item})
        if items:
            return items
    skip = {".git", "__pycache__", "node_modules", ".venv", "venv"}
    found = []
    for root, dirs, files in os.walk(repo):
        dirs[:] = sorted(name for name in dirs if name not in skip)
        found.extend(Path(root, name).relative_to(repo).as_posix() for name in files)
    return sorted(found)
def read(repo, rel):
    try:
        return (repo / rel).read_bytes().decode("utf-8-sig", "replace")
    except OSError:
        return ""
def parse(repo, rel):
    try:
        return ast.parse(read(repo, rel))
    except (SyntaxError, ValueError):
        return None
def walk_tree(node, scope=(), depth=0):
    yield node, scope, depth
    inner = scope + (node.name,) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else scope
    lazy = depth + 1 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else depth
    for child in ast.iter_child_nodes(node):
        yield from walk_tree(child, inner, lazy)
def module_of(rel):
    parts = rel[:-3].split("/")
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
def candidates(module, rel, node):
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    base = node.module or ""
    if node.level:
        package = module if rel.endswith("__init__.py") else module.rpartition(".")[0]
        for _ in range(node.level - 1):
            package = package.rpartition(".")[0]
        if not package:
            return []
        base = package + "." + base if base else package
    names = [base] if base else []
    names += [base + "." + alias.name if base else alias.name for alias in node.names if alias.name != "*"]
    return names
def resolve(name, names):
    while name:
        if name in names:
            return name
        name = name.rpartition(".")[0]
    return None
def function_sizes(node, prefix=()):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            key = prefix + (child.name,)
            if not isinstance(child, ast.ClassDef):
                yield ".".join(key), child.end_lineno - child.lineno + 1
            yield from function_sizes(child, key)
        else:
            yield from function_sizes(child, prefix)
def exception_names(type_node):
    if type_node is None:
        return ["bare"]
    nodes = type_node.elts if isinstance(type_node, ast.Tuple) else [type_node]
    return [node.id if isinstance(node, ast.Name) else getattr(node, "attr", "unknown") for node in nodes]
def silent_statement(stmt):
    if isinstance(stmt, (ast.Pass, ast.Continue, ast.Break)):
        return True
    return isinstance(stmt, ast.Return) and (stmt.value is None or (isinstance(stmt.value, ast.Constant) and stmt.value.value is None))
def sccs(names, graph):
    sys.setrecursionlimit(max(5000, 4 * len(names)))
    index, low, stack, on_stack, found, counter = {}, {}, [], set(), [], [0]

    def visit(node):
        index[node] = low[node] = counter[0]
        counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for neighbour in sorted(graph[node]):
            if neighbour not in index:
                visit(neighbour)
                low[node] = min(low[node], low[neighbour])
            elif neighbour in on_stack:
                low[node] = min(low[node], index[neighbour])
        if low[node] == index[node]:
            component = [stack.pop()]
            on_stack.discard(component[0])
            while component[-1] != node:
                popped = stack.pop()
                on_stack.discard(popped)
                component.append(popped)
            if len(component) > 1 or node in graph[node]:
                found.append(sorted(component))

    for name in sorted(names):
        if name not in index:
            visit(name)
    return sorted(found)
def scan_imports(repo, veil_files):
    modules = {module_of(rel): rel for rel in veil_files}
    names = set(modules)
    top = {name: set() for name in names}
    lazy = {name: set() for name in names}
    reverse = {}
    for rel in veil_files:
        module, tree = module_of(rel), parse(repo, rel)
        if tree is None:
            continue
        targets = set()
        # Structural parent <-> direct child package edges are not import cycles and never join the graph.
        for node, _, depth in walk_tree(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for raw in candidates(module, rel, node):
                    if raw == TARGET or raw.startswith(TARGET + "."):
                        targets.add(raw)
                    resolved = resolve(raw, names)
                    if resolved and resolved != module and resolved.rpartition(".")[0] != module and module.rpartition(".")[0] != resolved:
                        (lazy if depth else top)[module].add(resolved)
        if targets:
            reverse[module] = sorted(targets)
    violators = sorted(name for name in reverse if not (name in ALLOWED_EXACT or any(name.startswith(p) for p in ALLOWED_PREFIX)))
    top_sccs = sccs(names, top)
    top_sets = [set(component) for component in top_sccs]
    full = {name: top[name] | lazy[name] for name in names}
    lazy_sccs = [component for component in sccs(names, full) if set(component) not in top_sets]
    return reverse, violators, top_sccs, lazy_sccs
def scan_ast(repo, veil_files):
    out = {"sqlite_files": 0, "sqlite_calls": 0, "sqlite": [], "silent": 0, "silent_issues": [], "private": 0, "private_issues": []}
    for rel in veil_files:
        tree = parse(repo, rel)
        if tree is None:
            continue
        sqlite_names, connect_names = set(), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                sqlite_names.update(a.asname or a.name.split(".")[0] for a in node.names if a.name in ("sqlite3", "sqlite3.dbapi2"))
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "sqlite3":
                for alias in node.names:
                    if alias.name in ("connect", "dbapi2"):
                        (connect_names if alias.name == "connect" else sqlite_names).add(alias.asname or alias.name)
        calls, per_scope = [], Counter()
        silent_seen, private_seen = Counter(), Counter()
        excluded = rel.startswith(STORAGE_PREFIX)
        for node, scope, _ in walk_tree(tree):
            qualified = ".".join(scope) or "<module>"
            if isinstance(node, ast.Call) and not excluded:
                func = node.func
                if (isinstance(func, ast.Attribute) and func.attr == "connect" and isinstance(func.value, ast.Name) and func.value.id in sqlite_names) or (isinstance(func, ast.Name) and func.id in connect_names):
                    per_scope[qualified] += 1
                    calls.append(f"{rel}|{qualified}|{per_scope[qualified]}")
            elif isinstance(node, ast.ExceptHandler):
                names = exception_names(node.type)
                if len(node.body) == 1 and silent_statement(node.body[0]) and ("Exception" in names or "BaseException" in names):
                    base = f"{rel}|{qualified}|{'+'.join(names)}"
                    silent_seen[base] += 1
                    out["silent"] += 1
                    out["silent_issues"].append(base if silent_seen[base] == 1 else f"{base}#{silent_seen[base]}")
            elif isinstance(node, ast.Attribute):
                attr = node.attr
                if attr.startswith("_") and not attr.startswith("__") and not (isinstance(node.value, ast.Name) and node.value.id in ("self", "cls")):
                    base = f"{rel}|{qualified}|{attr}"
                    private_seen[base] += 1
                    out["private"] += 1
                    out["private_issues"].append(base if private_seen[base] == 1 else f"{base}#{private_seen[base]}")
        if calls:
            out["sqlite_files"] += 1
            out["sqlite_calls"] += len(calls)
            out["sqlite"].extend(calls)
    for key in ("sqlite", "silent_issues", "private_issues"):
        out[key] = sorted(out[key])
    return out
def scan_big(repo, tracked_files):
    files, functions = [], []
    for rel in tracked_files:
        if not rel.endswith(CODE_SUFFIXES):
            continue
        parts = rel.split("/")
        if "tests" in parts or (len(parts) > 1 and parts[0] not in BIG_ROOTS):
            continue
        if len(read(repo, rel).splitlines()) > FILE_LIMIT:
            files.append(rel)
        tree = parse(repo, rel) if rel.endswith(".py") else None
        if tree is not None:
            functions.extend(f"{rel}|{qualified}" for qualified, size in function_sizes(tree) if size > FUNC_LIMIT)
    return sorted(set(files)), sorted(set(functions))
def scan_skips(repo, test_files):
    found, skip_names = set(), {"skip", "skipif", "skipunless", "expectedfailure"}
    for rel in test_files:
        tree = parse(repo, rel)
        if tree is None:
            continue
        module = rel[:-3].replace("/", ".")
        for node, scope, _ in walk_tree(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                for decorator in node.decorator_list:
                    target = decorator.func if isinstance(decorator, ast.Call) else decorator
                    name = target.id if isinstance(target, ast.Name) else getattr(target, "attr", None)
                    if isinstance(name, str) and name.lower() in skip_names:
                        found.add(f"{module}::{'.'.join(scope + (node.name,))}")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "skipTest":
                found.add(f"{module}::{'.'.join(scope) or '<module>'}")
    return sorted(found)
def normalize_backend_route(value):
    if not value.startswith("/api/"):
        return None
    text = re.sub(r"/{2,}", "/", value.split("?")[0].split("#")[0]).rstrip("/")
    return text if text == "/api" or text.startswith("/api/") else None
def normalize_js_route(raw):
    prefix = "${" in raw
    text = raw.split("${")[0].split("?")[0].split("#")[0]
    text = re.sub(r"/{2,}", "/", text)
    if text.endswith("/"):
        prefix, text = True, text.rstrip("/")
    return (text, prefix) if text.startswith("/api/") else None
def scan_dead_routes(repo, tracked_files):
    routes = set()
    for rel in ROUTE_FILES:
        tree = parse(repo, rel) if rel in tracked_files else None
        if tree is not None:
            routes.update(route for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str) for route in [normalize_backend_route(node.value)] if route)
    references = set()
    for rel in tracked_files:
        if rel.startswith(CSS_ROOT + "/") and rel.endswith((".js", ".cjs")):
            references.update(reference for match in ROUTE_RE.finditer(read(repo, rel)) for reference in [normalize_js_route(match.group(0))] if reference)

    def used(route):
        return any(js == route or js.startswith(route + "/") or (prefix and route.startswith(js + "/")) for js, prefix in references)

    return sorted(route for route in routes if not used(route))
def find_ruff(explicit):
    for value in (explicit, os.environ.get("RUFF_BIN")):
        if value:
            expanded = os.path.expanduser(value)
            return os.path.abspath(expanded) if os.path.isfile(expanded) else shutil.which(value)
    return shutil.which("ruff")
def normalize_path(filename, repo):
    text = str(filename).replace("\\", "/")
    raw = Path(str(filename))
    if raw.is_absolute():
        try:
            return raw.resolve().relative_to(repo.resolve()).as_posix()
        except ValueError:
            return "<outside>/" + raw.name
    return text[2:] if text.startswith("./") else text
def scan_ruff(repo, tracked_files, binary):
    config = RUFF_CONFIG if (repo / RUFF_CONFIG).is_file() else None

    def unavailable(reason):
        return {"available": False, "reason": reason, "config": config}, 0, {}, []

    if not binary:
        return unavailable("not-found")
    targets = [rel for rel in tracked_files if rel.endswith(".py") and rel.split("/")[0] in RUFF_DIRS and (repo / rel).is_file()]
    if not targets:
        return unavailable("no-targets")
    command = [binary, "check", "--no-cache", "--output-format=json"]
    if config:
        command += ["--config", str(repo / RUFF_CONFIG)]
    try:
        proc = subprocess.run(command + targets, cwd=str(repo), capture_output=True, timeout=240, check=False)
    except subprocess.TimeoutExpired:
        return unavailable("timeout")
    except (OSError, subprocess.SubprocessError):
        return unavailable("launch-error")
    if proc.returncode not in (0, 1):
        return unavailable(f"exit-{proc.returncode}")
    try:
        diagnostics = json.loads(proc.stdout.decode("utf-8", "replace"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return unavailable("invalid-json")
    issues, by_code, total, seen = [], Counter(), 0, Counter()
    for diagnostic in diagnostics:
        if not isinstance(diagnostic, dict):
            continue
        path = normalize_path(diagnostic.get("filename") or "", repo)
        code = str(diagnostic.get("code") or "UNKNOWN")
        message = " ".join(str(diagnostic.get("message") or "").split())
        if path:
            base = f"{path}|{code}|{message}"
            seen[base] += 1
            issues.append(base if seen[base] == 1 else f"{base}#{seen[base]}")
            by_code[code] += 1
            total += 1
    return {"available": True, "reason": None, "config": config}, total, dict(sorted(by_code.items())), sorted(issues)
def build_snapshot(repo, ruff_binary):
    files = tracked(repo)
    python_files = [rel for rel in files if rel.endswith(".py")]
    veil_files = [rel for rel in python_files if rel.startswith("veil/")]
    test_files = [rel for rel in python_files if rel.startswith("tests/")]
    desktop_files = [rel for rel in files if rel.startswith("desktop/") and rel.endswith((".js", ".cjs"))]
    css_files = [rel for rel in files if rel.startswith(CSS_ROOT + "/") and rel.endswith(".css")]
    big_files, big_functions = scan_big(repo, files)
    reverse, violators, top_sccs, lazy_sccs = scan_imports(repo, veil_files)
    ast_metrics = scan_ast(repo, veil_files)
    dead_routes = scan_dead_routes(repo, files)
    skipped = scan_skips(repo, test_files)
    ruff, ruff_total, ruff_codes, ruff_issues = scan_ruff(repo, files, ruff_binary)
    commit = (git(repo, "rev-parse", "--short=12", "HEAD") or "").strip() or "unknown"
    issues = {"big_file": big_files, "big_function": big_functions, "reverse_import": violators,
              "sqlite_connect": ast_metrics["sqlite"], "ruff": ruff_issues, "dead_route": dead_routes,
              "skipped_test": skipped, "silent_exception": ast_metrics["silent_issues"],
              "private_attr": ast_metrics["private_issues"]}
    metrics = {
        "loc_veil_py": sum(len(read(repo, rel).splitlines()) for rel in veil_files),
        "loc_desktop_js": sum(len(read(repo, rel).splitlines()) for rel in desktop_files),
        "loc_tests_py": sum(len(read(repo, rel).splitlines()) for rel in test_files),
        "big_files": len(big_files), "big_functions": len(big_functions),
        "reverse_import_violations": len(violators), "reverse_import_modules": len(reverse),
        "sqlite_outside_storage_files": ast_metrics["sqlite_files"], "sqlite_outside_storage_calls": ast_metrics["sqlite_calls"],
        "top_level_scc": len(top_sccs), "lazy_scc": len(lazy_sccs),
        "ruff_total": ruff_total if ruff["available"] else None,
        "silent_exception": ast_metrics["silent"], "css_files": len(css_files),
        "css_important": sum(len(IMPORTANT_RE.findall(read(repo, rel))) for rel in css_files),
        "private_attr": ast_metrics["private"], "dead_routes": len(dead_routes), "skipped_tests": len(skipped),
    }
    return {"schema": SCHEMA, "version": VERSION, "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "commit": commit, "ruff": ruff, "metrics": metrics, "ruff_by_code": ruff_codes if ruff["available"] else {},
            "issues": issues, "details": {"reverse_import_modules": sorted(reverse), "top_level_sccs": top_sccs, "lazy_sccs": lazy_sccs},
            "thresholds": {"file_lines": FILE_LIMIT, "function_lines": FUNC_LIMIT}}
def load_snapshot(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取基线快照 {path.name}（{type(exc).__name__}）") from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or data.get("version") != VERSION or not isinstance(data.get("metrics"), dict) or not isinstance(data.get("issues"), dict):
        raise ValueError("不支持的基线快照（schema/version/metrics/issues）")
    return data
def save_snapshot(path, snapshot):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
def diff(current, baseline):
    return current - baseline if isinstance(current, int) and isinstance(baseline, int) else None
def compare(current, baseline):
    current_metrics, baseline_metrics = current["metrics"], baseline.get("metrics") or {}
    metric_rows = [(label, current_metrics.get(key), baseline_metrics.get(key), diff(current_metrics.get(key), baseline_metrics.get(key))) for key, label in METRICS]
    current_available, baseline_available = bool((current.get("ruff") or {}).get("available")), bool((baseline.get("ruff") or {}).get("available"))
    current_codes, baseline_codes = current.get("ruff_by_code") or {}, baseline.get("ruff_by_code") or {}
    ruff_rows = []
    for code in sorted(set(current_codes) | set(baseline_codes)):
        current_value = current_codes.get(code) if current_available else None
        baseline_value = baseline_codes.get(code) if baseline_available else None
        ruff_rows.append((code, current_value, baseline_value, diff(current_value, baseline_value)))
    baseline_issues, categories = baseline.get("issues") or {}, {}
    for category, label in CATEGORIES:
        current_keys = set(current["issues"].get(category) or [])
        baseline_keys = set(baseline_issues.get(category) or [])
        comparable = category in baseline_issues and (category != "ruff" or (current_available and baseline_available))
        categories[category] = {"label": label, "ok": comparable, "current": len(current_keys) if comparable or category != "ruff" else None,
                                "known": len(current_keys & baseline_keys) if comparable else None,
                                "added": sorted(current_keys - baseline_keys) if comparable else None,
                                "resolved": sorted(baseline_keys - current_keys) if comparable else None}
    return {"metrics": metric_rows, "ruff": ruff_rows, "ruff_available": (current_available, baseline_available), "categories": categories}
def fmt(value):
    return "不可用" if value is None else str(value)
def fmt_delta(value):
    return "—" if value is None else ("0" if value == 0 else (f"{value:+d}" if value > 0 else str(value)))
def table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] + ["---:"] * (len(headers) - 1)) + " |"]
    lines.extend("| " + " | ".join(str(cell) for cell in row) + " |" for row in rows)
    return lines
def issue_text(category, key):
    if category in ("big_file", "big_function"):
        path, _, qualified = key.partition("|")
        return f"`{path}`" + (f" · `{qualified}`" if qualified else "")
    if category == "ruff":
        path, _, rest = key.partition("|")
        code, _, message = rest.partition("|")
        return f"`{path}` · `{code}` · {message}"
    parts = key.split("|")
    if len(parts) == 3 and category in ("sqlite_connect", "silent_exception", "private_attr"):
        return f"`{parts[0]}` · `{parts[1]}` · `{parts[2]}`"
    return f"`{key}`"
def change_blocks(categories, field):
    lines = []
    for category, _ in CATEGORIES:
        entry = categories[category]
        if entry["ok"] and entry[field]:
            lines += ["", f"#### {entry['label']}（{len(entry[field])}）", ""]
            lines += [f"- {issue_text(category, key)}" for key in entry[field]]
    return lines
def render(snapshot, baseline=None, baseline_name=None, comparison=None):
    ruff = snapshot["ruff"]
    lines = ["# VEIL 仓库健康报告", "", f"- 生成时间（UTC）：{snapshot['generated_at']}", f"- 当前提交：`{snapshot['commit']}`",
             "- 基线快照：无（首次生成基线）" if baseline is None else f"- 基线快照：`{baseline_name}`（生成于 {baseline.get('generated_at')}，提交 `{baseline.get('commit')}`）",
             f"- Ruff：可用（配置 {ruff['config'] or 'Ruff 默认配置'}；诊断 {snapshot['metrics']['ruff_total']} 条）" if ruff["available"] else f"- Ruff：不可用（{ruff.get('reason') or 'unknown'}）；相关指标标记为不可用，报告继续。"]
    scc_count, violations = snapshot["metrics"]["top_level_scc"], snapshot["metrics"]["reverse_import_violations"]
    lines += ["", "## 关键红线", ""]
    if scc_count or violations:
        lines.append("> **红线告警：以下架构红线出现异常，必须处理。**")
        if scc_count:
            members = "；".join("{" + ", ".join(c) + "}" for c in snapshot["details"]["top_level_sccs"])
            lines.append(f"> - 顶层导入 SCC = {scc_count}（成员：{members}）")
        if violations:
            offenders = "、".join(f"`{name}`" for name in snapshot["issues"]["reverse_import"])
            lines.append(f"> - veil_agent 反向导入违规 = {violations}（违规模块：{offenders}）")
    else:
        lines.append("- 正常：顶层导入 SCC = 0；veil_agent 反向导入违规 = 0（允许集：`veil.__main__`、`veil.server.*`）。")
    if comparison:
        lines += ["", "## 指标变化", ""]
        lines += table(["指标", "当前", "基线", "变化"], [(label, fmt(c), fmt(b), fmt_delta(d)) for label, c, b, d in comparison["metrics"]])
    else:
        lines += ["", "## 当前指标", ""]
        lines += table(["指标", "当前"], [(label, fmt(snapshot["metrics"].get(key))) for key, label in METRICS])
    if ruff["available"] or (baseline or {}).get("ruff", {}).get("available"):
        lines += ["", "## Ruff 存量诊断（按 code）", ""]
        if comparison:
            current_ok, baseline_ok = comparison["ruff_available"]
            lines += table(["code", "当前", "基线", "变化"], [(code, fmt(c) if current_ok else "不可用", fmt(b) if baseline_ok else "不可用", fmt_delta(d)) for code, c, b, d in comparison["ruff"]])
        else:
            lines += table(["code", "当前"], sorted(snapshot["ruff_by_code"].items()))
    if comparison is None:
        lines += ["", "## 当前存量问题", "", "> 本次未提供基线快照，以下为首次生成基线的当前存量。", ""]
        lines += table(["类别", "数量"], [(label, len(snapshot["issues"].get(cat) or [])) for cat, label in CATEGORIES])
        for cat, label in CATEGORIES:
            keys = snapshot["issues"].get(cat) or []
            if keys:
                lines += ["", f"### {label}（{len(keys)}）", ""]
                lines += ["- 完整条目见 `--out` 生成的 JSON 快照。"] if cat in JSON_ONLY else [f"- {issue_text(cat, key)}" for key in keys]
    else:
        rows = []
        for cat, label in CATEGORIES:
            entry = comparison["categories"][cat]
            rows.append((label, entry["known"], len(entry["added"]), len(entry["resolved"]), entry["current"]) if entry["ok"]
                        else (label, "—", "—", "—", "不可用" if entry["current"] is None else entry["current"]))
        lines += ["", "## 问题对比（added / known / resolved）", ""]
        lines += table(["类别", "已知存量（known）", "新增（added）", "已解决（resolved）", "当前合计"], rows)
        added = sum(len(e["added"]) for e in comparison["categories"].values() if e["ok"])
        resolved = sum(len(e["resolved"]) for e in comparison["categories"].values() if e["ok"])
        lines += ["", f"### 新增问题（{added}）", ""] + (change_blocks(comparison["categories"], "added") or ["- 无新增问题。"])
        lines += ["", f"### 已解决（{resolved}）", ""] + (change_blocks(comparison["categories"], "resolved") or ["- 无已解决问题。"])
    lines += FOOTER
    return "\n".join(lines) + "\n"
def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass
    parser = argparse.ArgumentParser(description="Deterministic, read-only VEIL repository health report.")
    parser.add_argument("--repo", default=None, help="Repository root (default: script parent).")
    parser.add_argument("--baseline", default=None, help="Previous snapshot JSON to compare.")
    parser.add_argument("--out", default=None, help="Write current snapshot JSON here.")
    parser.add_argument("--ruff", default=None, help="Ruff executable override.")
    args = parser.parse_args(argv)
    repo = (Path(args.repo).expanduser() if args.repo else Path(__file__).resolve().parent.parent).resolve()
    if not repo.is_dir():
        print(f"error: repository directory not found: {repo.name}", file=sys.stderr)
        return 2
    baseline = None
    if args.baseline:
        try:
            baseline = load_snapshot(Path(args.baseline).expanduser())
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    snapshot = build_snapshot(repo, find_ruff(args.ruff))
    report = render(snapshot, baseline, Path(args.baseline).name if baseline else None, compare(snapshot, baseline) if baseline else None)
    if args.out:
        try:
            save_snapshot(Path(args.out).expanduser(), snapshot)
        except OSError as exc:
            print(f"error: cannot write snapshot {Path(args.out).name} ({type(exc).__name__})", file=sys.stderr)
            return 2
    sys.stdout.write(report)
    return 0
if __name__ == "__main__":
    sys.exit(main())
