"""SQL 边界扫描器：服务层不写 SQL（sql_boundary）、仓储层不做裁决（data_policy）两条棘轮规则。

规则口径：
- sql_boundary 扫描 core/ 与 web/（core/infrastructure 除外）：
    conn_execute   在 conn 类接收者上调用 execute/executemany/executescript/fetchone/fetchall
    sqlite_connect 直接 sqlite3.connect(...)
    schema_probe   字符串含 sqlite_master 或以 PRAGMA 开头
    sql_literal    字符串以 SELECT/INSERT/UPDATE/DELETE/WITH/CREATE/DROP/ALTER 开头
    repository_import web/routes/ 下导入 data.repositories（路由层只调服务层，不直接拿仓储读写）
- data_policy 扫描 data/：
    policy_import    import reject/inconsistent/fail/WorkbenchCommandRejected
    policy_raise     raise WorkbenchCommandRejected(...) 或调用 reject(/inconsistent(/fail(
    identifier_param 函数形参被拼进含 FROM/INTO/UPDATE/JOIN 的 SQL 里（按表名读表的逃生口）

用法：
    python -m tools.scan_sql_boundary [--rule sql_boundary|data_policy|all] [--json] [--fail-on-new]
                                      [--refresh [--allow-growth]] [--quiet-when-clean]
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from tools.boundary_baseline import add_ratchet_arguments, evaluate_ratchet_rule
from tools.path_roles import iter_files

RULE_SQL_BOUNDARY = "sql_boundary"
RULE_DATA_POLICY = "data_policy"
RULES: Tuple[str, ...] = (RULE_SQL_BOUNDARY, RULE_DATA_POLICY)

SQL_BOUNDARY_ROOTS: Tuple[str, ...] = ("core", "web")
SQL_BOUNDARY_EXCLUDED_PREFIXES: Tuple[str, ...] = ("core/infrastructure/",)
DATA_POLICY_ROOTS: Tuple[str, ...] = ("data",)
ROUTE_PREFIX = "web/routes/"
REPOSITORY_PACKAGE = "data.repositories"

CONN_METHODS = frozenset({"execute", "executemany", "executescript", "fetchone", "fetchall"})
CONN_NAMES = frozenset({"conn", "connection", "db", "cursor", "cur"})
POLICY_NAMES = frozenset({"reject", "inconsistent", "fail", "WorkbenchCommandRejected"})
POLICY_EXCEPTIONS = frozenset({"WorkbenchCommandRejected"})
POLICY_CALLS = frozenset({"reject", "inconsistent", "fail"})

_SQL_LITERAL_RE = re.compile(r"^\s*(?:_\s+)?(SELECT|INSERT|UPDATE|DELETE|WITH|CREATE|DROP|ALTER)\s+\S", re.IGNORECASE)
_PRAGMA_RE = re.compile(r"^\s*PRAGMA\s+\S", re.IGNORECASE)
_IDENTIFIER_SQL_RE = re.compile(r"\b(FROM|INTO|UPDATE|JOIN)\s*$|\b(FROM|INTO|UPDATE|JOIN)\s+\S*$", re.IGNORECASE)

BASELINE_NOTES = {
    RULE_SQL_BOUNDARY: "服务层不写 SQL 棘轮基线：SQL 文本只允许在 data/repositories 与 core/infrastructure；条目只减不增，刷新走 --refresh。",
    RULE_DATA_POLICY: "仓储层不做裁决棘轮基线：data/ 不得 import/raise 业务拒绝，也不得把形参当表名拼 SQL；条目只减不增，刷新走 --refresh。",
}


def _receiver_tail(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _receiver_tail(node.func)
    return None


def _is_conn_like(node: ast.AST) -> bool:
    tail = _receiver_tail(node)
    return tail is not None and tail in CONN_NAMES


def _docstring_node_ids(tree: ast.AST) -> Set[int]:
    """仅收集模块、类、普通函数和异步函数首条真实 docstring 的字符串常量节点 id。"""
    ids: Set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                ids.add(id(first.value))
    return ids


def _joined_str_child_ids(tree: ast.AST) -> Set[int]:
    """收集 f-string 直接子常量节点 id，避免 JoinedStr 整体扫描后再被子常量重复计数。"""
    ids: Set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    ids.add(id(value))
    return ids


def _string_text(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else "_"
            for value in node.values
        )
    return None


def _call_name(node: ast.Call) -> Optional[str]:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _repository_module(module: str) -> bool:
    return module == REPOSITORY_PACKAGE or module.startswith(REPOSITORY_PACKAGE + ".")


def _imports_repository(node: Union[ast.Import, ast.ImportFrom]) -> bool:
    if isinstance(node, ast.Import):
        return any(_repository_module(alias.name) for alias in node.names)
    if node.level or node.module is None:
        return False
    return (
        _repository_module(node.module)
        or node.module == "data"
        and any(alias.name == "repositories" for alias in node.names)
    )


def scan_sql_boundary_file(rel_path: str, source: str) -> List[Dict[str, Any]]:
    """返回该文件的命中列表：{kind, line}。解析失败直接抛错，门禁 fail closed。"""
    tree = ast.parse(source, filename=rel_path)
    skip_string_ids = _docstring_node_ids(tree) | _joined_str_child_ids(tree)
    hits: List[Dict[str, Any]] = []
    route = rel_path.startswith(ROUTE_PREFIX)
    for node in ast.walk(tree):
        if route and isinstance(node, (ast.Import, ast.ImportFrom)) and _imports_repository(node):
            hits.append({"kind": "repository_import", "line": node.lineno})
        if isinstance(node, ast.Call):
            name = _call_name(node)
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in CONN_METHODS
                and _is_conn_like(node.func.value)
            ):
                hits.append({"kind": "conn_execute", "line": node.lineno})
            elif (
                name == "connect"
                and isinstance(node.func, ast.Attribute)
                and _receiver_tail(node.func.value) == "sqlite3"
            ):
                hits.append({"kind": "sqlite_connect", "line": node.lineno})
        if id(node) in skip_string_ids:
            continue
        text = _string_text(node)
        if text is None:
            continue
        if "sqlite_master" in text.lower() or _PRAGMA_RE.match(text):
            hits.append({"kind": "schema_probe", "line": getattr(node, "lineno", 0)})
        elif _SQL_LITERAL_RE.match(text):
            hits.append({"kind": "sql_literal", "line": getattr(node, "lineno", 0)})
    return hits


def _function_param_names(node: ast.AST) -> Set[str]:
    names: Set[str] = set()
    args = getattr(node, "args", None)
    if args is None:
        return names
    for arg in list(args.args) + list(args.posonlyargs) + list(args.kwonlyargs):
        names.add(arg.arg)
    if args.vararg:
        names.add(args.vararg.arg)
    if args.kwarg:
        names.add(args.kwarg.arg)
    names.discard("self")
    names.discard("cls")
    return names


def _identifier_param_hits(func: ast.AST, params: Set[str]) -> List[int]:
    lines: List[int] = []
    nested: Set[int] = set()
    for node in ast.walk(func):
        if isinstance(node, ast.BinOp):
            if id(node) in nested:
                continue
            leaves: List[ast.AST] = []
            stack: List[ast.AST] = [node]
            while stack:
                current = stack.pop()
                if isinstance(current, ast.BinOp):
                    if current is not node:
                        nested.add(id(current))
                    stack.append(current.right)
                    stack.append(current.left)
                else:
                    leaves.append(current)
            for index, leaf in enumerate(leaves):
                if isinstance(leaf, ast.Name) and leaf.id in params and index > 0:
                    previous = leaves[index - 1]
                    text = _string_text(previous)
                    if text and _IDENTIFIER_SQL_RE.search(text):
                        lines.append(node.lineno)
                        break
        elif isinstance(node, ast.JoinedStr):
            text_before = ""
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    text_before += value.value
                elif isinstance(value, ast.FormattedValue):
                    inner = value.value
                    if isinstance(inner, ast.Name) and inner.id in params and _IDENTIFIER_SQL_RE.search(text_before):
                        lines.append(node.lineno)
                        break
                    text_before += " "
    return lines


def scan_data_policy_file(rel_path: str, source: str) -> List[Dict[str, Any]]:
    tree = ast.parse(source, filename=rel_path)
    hits: List[Dict[str, Any]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in POLICY_NAMES:
                    hits.append({"kind": "policy_import", "line": node.lineno})
        elif isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            name = _call_name(node.exc)
            if name in POLICY_EXCEPTIONS:
                hits.append({"kind": "policy_raise", "line": node.lineno})
        elif isinstance(node, ast.Call):
            name = _call_name(node)
            if isinstance(node.func, ast.Name) and name in POLICY_CALLS:
                hits.append({"kind": "policy_raise", "line": node.lineno})
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = _function_param_names(node)
            if params:
                for line in _identifier_param_hits(node, params):
                    hits.append({"kind": "identifier_param", "line": line})
    return hits


def _read(repo_root: str, rel_path: str) -> str:
    with open(os.path.join(repo_root, rel_path), encoding="utf-8") as handle:
        return handle.read()


def scan(rule: str, repo_root: str) -> Dict[str, Any]:
    if rule == RULE_SQL_BOUNDARY:
        roots: Sequence[str] = SQL_BOUNDARY_ROOTS
        files = [
            path
            for path in iter_files(repo_root, roots, (".py",))
            if not path.startswith(SQL_BOUNDARY_EXCLUDED_PREFIXES)
        ]
        scanner = scan_sql_boundary_file
    elif rule == RULE_DATA_POLICY:
        roots = DATA_POLICY_ROOTS
        files = iter_files(repo_root, roots, (".py",))
        scanner = scan_data_policy_file
    else:
        raise ValueError(f"未知规则：{rule}")
    entries: List[Dict[str, Any]] = []
    for rel_path in files:
        hits = scanner(rel_path, _read(repo_root, rel_path))
        by_kind: Dict[str, List[int]] = {}
        for hit in hits:
            by_kind.setdefault(str(hit["kind"]), []).append(int(hit["line"]))
        for kind, lines in sorted(by_kind.items()):
            entries.append({"path": rel_path, "kind": kind, "count": len(lines), "lines": sorted(lines)})
    return {
        "rule": rule,
        "scan_roots": list(roots),
        "file_count": len(files),
        "entries": entries,
        "total": sum(int(entry["count"]) for entry in entries),
    }


def render_text(result: Dict[str, Any]) -> str:
    entries = result["entries"]
    lines = [
        f"[{result['rule']}] 扫描 {result['file_count']} 个文件，命中 {result['total']} 处，涉及 "
        f"{len({str(entry['path']) for entry in entries})} 个文件"
    ]
    by_kind: Dict[str, int] = {}
    for entry in entries:
        by_kind[str(entry["kind"])] = by_kind.get(str(entry["kind"]), 0) + int(entry["count"])
    for kind, count in sorted(by_kind.items()):
        lines.append(f"  {kind}: {count}")
    for entry in sorted(entries, key=lambda item: (-int(item["count"]), str(item["path"]), str(item["kind"])))[:15]:
        lines.append(
            f"  {entry['count']:3d}  {entry['path']}  ({entry['kind']}: 行 {', '.join(str(x) for x in entry['lines'][:6])})"
        )
    return "\n".join(lines)


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SQL 边界棘轮扫描器（服务层不写 SQL / 仓储层不做裁决）")
    parser.add_argument("--rule", choices=list(RULES) + ["all"], default="all")
    add_ratchet_arguments(parser)
    return parser.parse_args(list(argv) if argv is not None else None)


def _error(message: str) -> None:
    print(f"[sql-boundary] {message}", file=sys.stderr, flush=True)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    rules = list(RULES) if args.rule == "all" else [args.rule]
    exit_code = 0
    results: Dict[str, Dict[str, Any]] = {}
    text_lines: List[str] = []
    for rule in rules:
        try:
            result = scan(rule, args.repo_root)
        except SyntaxError as exc:
            _error(f"源码解析失败，门禁已阻断：{exc}")
            return 2
        results[rule] = result
        code, lines = evaluate_ratchet_rule(
            args,
            rule=rule,
            result=result,
            note=BASELINE_NOTES[rule],
            render_text=render_text,
            error_fn=_error,
        )
        exit_code = max(exit_code, code)
        text_lines.extend(lines)
    if args.json:
        payload: Dict[str, Any] = (
            results[rules[0]]
            if len(rules) == 1
            else {
                "rule": "all",
                "rules": results,
                "entries": [entry for item in results.values() for entry in item["entries"]],
                "total": sum(item["total"] for item in results.values()),
            }
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for line in text_lines:
            print(line, flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
