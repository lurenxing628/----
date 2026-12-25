"""SCIP 精确引用确认。

本模块只服务 ``scan_dead_code_islands.py --mode precise``。
``load_precise_index`` 是精确模式的前置检查与读取入口（工作区干净、scip CLI、索引文件、索引版本是 HEAD），
扫描器在跑调用图之前调用它；前置条件不满足时抛明确错误，不回退到快模式。
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

from .ast_nodes import COMPREHENSION_NODES, FUNCTION_NODES, lambda_label
from .model import CodeRoles, FunctionRecord, UsageEvidence, rel_join
from .scope import CLASS, COMPREHENSION, FUNCTION, MODULE, Scope, build_scopes
from .source_ast import (
    Span2D,
    char_to_utf16_col,
    identifier_span_utf16,
    is_always_true_test,
    parse_source,
    runtime_if_branches,
    utf16_col,
)

SCIP_INDEX = os.path.join(".codestable", "checkup", "latest", "scip", "index.scip")
DEFINITION_ROLE = 1
_VERSION_RE = re.compile(r"\baps\s+([0-9a-f]{40})\b")
_SymbolKey = Tuple[str, str]  # (doc_rel_for_local_or_empty, scip_symbol)

# 流敏感绑定原子：
# ("def", Span2D) | ("from", orig_name) | ("mod", mod_name) | ("builtin", name)
# | ("self", "") | ("class", id) | ("lambda", id) | ("lazy", fn_id)
# | ("other", "") | ("unbound", "")
_Atom = Tuple[str, Any]
_Env = Dict[str, FrozenSet[_Atom]]
_EMPTY_ATOMS: FrozenSet[_Atom] = frozenset()
_SELF_SET: FrozenSet[_Atom] = frozenset((("self", ""),))
_OTHER_SET: FrozenSet[_Atom] = frozenset((("other", ""),))
_UNBOUND_ATOM: _Atom = ("unbound", "")
_UNBOUND_SET: FrozenSet[_Atom] = frozenset((_UNBOUND_ATOM,))

_ATTR_ALLOWED_ROLES: Dict[str, FrozenSet[str]] = {
    "load": frozenset({"func", "getter"}),
    "store": frozenset({"setter"}),
    "del": frozenset({"deleter"}),
    "aug": frozenset({"func", "getter", "setter"}),
}
_CTOR_METHODS = ("__new__", "__init__", "__post_init__")

_INSPECTION_BUILTINS = frozenset(
    {
        "callable",
        "isinstance",
        "issubclass",
        "id",
        "hash",
        "repr",
        "type",
        "hasattr",
        "getattr",
        "setattr",
        "delattr",
        "vars",
        "dir",
        "bool",
        "len",
    }
)
_LAZY_CREATORS = frozenset({"map", "filter", "enumerate", "zip", "reversed"})
_LAZY_CONSUMERS = frozenset(
    {"list", "tuple", "set", "dict", "frozenset", "sorted", "sum", "any", "all", "next", "min", "max"}
)
_KEY_HO_BUILTINS = frozenset({"sorted", "min", "max"})


@dataclass(frozen=True)
class _DefEntry:
    rel: str
    name_span: Span2D
    owner_scope: Scope
    is_method: bool
    role: str  # "func" | "getter" | "setter" | "deleter"
    func_name: str
    qual: Optional[str]


@dataclass(frozen=True)
class _RefSite:
    kind: str  # "name" | "attr"
    name: str
    scope: Scope
    source_qual: str
    ctx_kind: str  # "load" | "store" | "del" | "aug"
    atoms: FrozenSet[_Atom]


@dataclass(frozen=True)
class _FileLayout:
    lines: Tuple[str, ...]
    defs_by_span: Dict[Span2D, _DefEntry]
    ref_sites: Dict[Span2D, _RefSite]
    has_star_import: bool


@dataclass(frozen=True)
class _DeferredFn:
    fn_id: int
    node: ast.AST
    scope: Scope
    prefix: str
    body_qual: str
    is_method: bool


@dataclass(frozen=True)
class _PendingRef:
    kind: str
    name: str
    scope: Scope
    source_qual: str
    ctx_kind: str
    owner_fn_id: Optional[int]
    bound_scope_id: Optional[int]
    lookup_name: Optional[str]
    local_atoms: FrozenSet[_Atom]


@dataclass(frozen=True)
class _FnParamLayout:
    pos_params: Tuple[str, ...]
    kwonly_params: FrozenSet[str]
    vararg: Optional[str]
    kwarg: Optional[str]
    is_method: bool
    is_static: bool
    is_classmethod: bool
    is_ctor: bool


class ScipUsageError(Exception):
    def __init__(self, code: str, message: str, hints: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hints = list(hints)


def load_precise_index(repo_root: str, index_path: Optional[str] = None) -> List[Dict]:
    """检查精确模式的前置条件并读出索引文档；任何一项不满足都抛 ScipUsageError。"""
    return _load_documents(repo_root, _require_fresh_index(repo_root, index_path=index_path))


def collect_scip_usage(
    repo_root: str, docs: List[Dict], records: Dict[str, FunctionRecord], roles: CodeRoles
) -> Dict[str, List[UsageEvidence]]:
    """docs 是 load_precise_index 读出的索引文档；证据来源取引用所在文件的角色（roles.of）。"""
    if not records or not docs:
        return {}
    record_quals = {(record.rel, record.line, record.name): record.qual for record in records.values()}
    record_files = {record.rel for record in records.values()}
    layout_cache: Dict[str, _FileLayout] = {}
    defs_by_symbol = _bind_definitions(repo_root, docs, record_quals, record_files, layout_cache)
    if not defs_by_symbol:
        return {}
    return _collect_references(docs, defs_by_symbol, layout_cache, roles)


def _require_fresh_index(repo_root: str, index_path: Optional[str] = None) -> str:
    if _git_dirty(repo_root):
        raise ScipUsageError(
            "dirty_worktree",
            "精确模式要求工作区干净,否则 SCIP 索引不能代表当前源码。",
            ["先提交或清理当前改动后重试。"],
        )
    if shutil.which("scip") is None:
        raise ScipUsageError(
            "missing_scip_cli",
            "未找到 scip CLI,无法做精确引用确认。",
            ["安装 scip CLI 后重试。"],
        )
    path = os.path.abspath(os.path.join(repo_root, index_path or SCIP_INDEX))
    if not os.path.isfile(path):
        raise ScipUsageError(
            "missing_index",
            f"未找到 SCIP 索引文件:{path}",
            [
                "先运行: python -m tools.symbol_locator build-index",
                "或运行: scip-python index . --project-name=aps --output .codestable/checkup/latest/scip/index.scip",
            ],
        )
    return path


def _git_dirty(repo_root: str) -> bool:
    proc = subprocess.run(["git", "status", "--porcelain"], cwd=repo_root, capture_output=True, text=True)
    return proc.returncode != 0 or bool(proc.stdout.strip())


def _load_documents(repo_root: str, path: str) -> List[Dict]:
    proc = subprocess.run(["scip", "print", "--json", path], cwd=repo_root, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ScipUsageError(
            "scip_print_failed",
            "scip print --json 读取索引失败:%s" % (proc.stderr.strip() or proc.stdout.strip()),
            ["确认 scip CLI 版本可读取当前 index.scip。"],
        )
    docs = _parse_scip_documents(proc.stdout)
    if not isinstance(docs, list):
        raise ScipUsageError("scip_json_invalid", "scip print JSON 中没有 documents 列表。")
    _require_index_version(repo_root, docs)
    return docs


def _parse_scip_documents(text: str) -> List[Dict]:
    stripped = text.strip()
    if not stripped:
        return []
    try:
        payload = json.loads(stripped)
    except ValueError:
        return _parse_ndjson(stripped.splitlines())
    if isinstance(payload, dict):
        docs = payload.get("documents")
        if isinstance(docs, list):
            return docs
        if "occurrences" in payload:
            return [payload]
    if isinstance(payload, list):
        return payload
    raise ScipUsageError("scip_json_invalid", "scip print JSON 中没有 documents 列表。")


def _parse_ndjson(lines: Iterable[str]) -> List[Dict]:
    docs = []
    try:
        for line in lines:
            raw = line.strip()
            if not raw:
                continue
            item = json.loads(raw)
            if isinstance(item, dict):
                docs.append(item)
    except ValueError as exc:
        raise ScipUsageError("scip_json_invalid", "scip print 输出不是合法 JSON。", [str(exc)]) from exc
    return docs


def _require_index_version(repo_root: str, docs: Sequence[Dict]) -> None:
    head = _git_head(repo_root)
    versions: Set[str] = set()
    for doc in docs:
        for occ in doc.get("occurrences") or []:
            symbol = str(occ.get("symbol") or "")
            versions.update(_VERSION_RE.findall(symbol))
    if head not in versions:
        sample = ", ".join(sorted(versions)[:3]) or "未发现 aps 版本号"
        raise ScipUsageError(
            "stale_index",
            f"SCIP 索引不是当前 HEAD。当前 HEAD={head[:12]},索引版本={sample}",
            ["重新运行: python -m tools.symbol_locator build-index"],
        )


def _git_head(repo_root: str) -> str:
    proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ScipUsageError("git_head_failed", "无法读取当前 git HEAD。", [proc.stderr.strip()])
    return proc.stdout.strip()


def _position_encoding(doc: Dict) -> str:
    raw = doc.get("position_encoding")
    if raw is None:
        raw = doc.get("positionEncoding")
    if raw in (1, "UTF8CodeUnitOffsetFromLineStart"):
        return "utf8"
    if raw in (3, "UTF32CodeUnitOffsetFromLineStart"):
        return "utf32"
    return "utf16"


def _col_to_utf16(lines: Sequence[str], line_no: int, col: int, encoding: str) -> Optional[int]:
    if encoding == "utf16":
        return col
    if line_no < 1 or line_no > len(lines):
        return None
    if encoding == "utf8":
        return utf16_col(lines[line_no - 1], col)
    return char_to_utf16_col(lines[line_no - 1], col)


def _occ_span(occ: Dict, encoding: str, lines: Sequence[str]) -> Optional[Span2D]:
    rng = occ.get("range")
    if not rng or len(rng) not in (3, 4):
        return None
    if len(rng) == 3:
        start_line, start_raw, end_line, end_raw = int(rng[0]) + 1, int(rng[1]), int(rng[0]) + 1, int(rng[2])
    else:
        start_line, start_raw, end_line, end_raw = int(rng[0]) + 1, int(rng[1]), int(rng[2]) + 1, int(rng[3])
    start_col = _col_to_utf16(lines, start_line, start_raw, encoding)
    end_col = _col_to_utf16(lines, end_line, end_raw, encoding)
    if start_col is None or end_col is None:
        return None
    return (start_line, start_col), (end_line, end_col)


def _is_attr_chain(node: ast.expr) -> bool:
    cur: ast.expr = node
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    return isinstance(cur, ast.Name)


def _has_builtin_decorator(node: ast.AST, dec_name: str) -> bool:
    assert isinstance(node, FUNCTION_NODES)
    for dec in node.decorator_list:
        if isinstance(dec, ast.Name) and dec.id == dec_name:
            return True
        if (
            isinstance(dec, ast.Attribute)
            and dec.attr == dec_name
            and isinstance(dec.value, ast.Name)
            and dec.value.id == "builtins"
        ):
            return True
    return False


def _is_staticmethod(node: ast.AST) -> bool:
    return _has_builtin_decorator(node, "staticmethod")


def _is_classmethod(node: ast.AST) -> bool:
    return _has_builtin_decorator(node, "classmethod")


def _def_role(node: ast.AST, is_method: bool) -> str:
    if not is_method:
        return "func"
    assert isinstance(node, FUNCTION_NODES)
    for dec in node.decorator_list:
        if isinstance(dec, ast.Attribute) and dec.attr in ("setter", "deleter") and _is_attr_chain(dec.value):
            return dec.attr
        if isinstance(dec, ast.Name) and dec.id == "property":
            return "getter"
        if (
            isinstance(dec, ast.Attribute)
            and dec.attr == "property"
            and isinstance(dec.value, ast.Name)
            and dec.value.id == "builtins"
        ):
            return "getter"
    return "func"


def _param_names(args: ast.arguments) -> List[str]:
    names = [arg.arg for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]]
    if args.vararg is not None:
        names.append(args.vararg.arg)
    if args.kwarg is not None:
        names.append(args.kwarg.arg)
    return names


def _fn_param_layout(node: ast.AST, is_method: bool) -> _FnParamLayout:
    assert isinstance(node, (*FUNCTION_NODES, ast.Lambda))
    args = node.args
    is_static = is_method and isinstance(node, FUNCTION_NODES) and _is_staticmethod(node)
    is_cls = is_method and isinstance(node, FUNCTION_NODES) and _is_classmethod(node)
    is_ctor = is_method and isinstance(node, FUNCTION_NODES) and node.name in _CTOR_METHODS
    return _FnParamLayout(
        pos_params=tuple(arg.arg for arg in [*args.posonlyargs, *args.args]),
        kwonly_params=frozenset(arg.arg for arg in args.kwonlyargs),
        vararg=args.vararg.arg if args.vararg is not None else None,
        kwarg=args.kwarg.arg if args.kwarg is not None else None,
        is_method=is_method,
        is_static=is_static,
        is_classmethod=is_cls,
        is_ctor=is_ctor,
    )


def _signature_outer_nodes(node: ast.AST) -> List[ast.AST]:
    assert isinstance(node, (*FUNCTION_NODES, ast.Lambda))
    outer: List[ast.AST] = [
        *node.args.defaults,
        *(value for value in node.args.kw_defaults if value is not None),
    ]
    if isinstance(node, FUNCTION_NODES):
        outer.extend(node.decorator_list)
        all_args = [
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
            node.args.vararg,
            node.args.kwarg,
        ]
        outer.extend(arg.annotation for arg in all_args if arg is not None and arg.annotation is not None)
        if node.returns is not None:
            outer.append(node.returns)
    return outer


def _merge_envs(envs: Sequence[_Env], *, track_unbound: bool = False) -> _Env:
    merged: _Env = {}
    for env in envs:
        for name, atoms in env.items():
            prev = merged.get(name)
            merged[name] = atoms if prev is None else (prev | atoms)
    if track_unbound and len(envs) > 1:
        for name, atoms in merged.items():
            if _UNBOUND_ATOM not in atoms and any(name not in env for env in envs):
                merged[name] = atoms | _UNBOUND_SET
    return merged


def _merge_env_into(dst: _Env, src: _Env) -> bool:
    changed = False
    for name, atoms in src.items():
        if not atoms:
            continue
        prev = dst.get(name)
        if prev is None:
            dst[name] = atoms
            changed = True
        elif not atoms.issubset(prev):
            dst[name] = prev | atoms
            changed = True
    return changed


def _accumulate_env(dst: _Env, src: _Env, *, track_unbound: bool) -> None:
    if track_unbound:
        for name, atoms in dst.items():
            if name not in src and _UNBOUND_ATOM not in atoms:
                dst[name] = atoms | _UNBOUND_SET
        for name, atoms in src.items():
            prev = dst.get(name)
            dst[name] = (atoms | _UNBOUND_SET) if prev is None else (prev | atoms)
        return
    _merge_env_into(dst, src)


def _ancestor_scope_ids(scope: Scope) -> FrozenSet[int]:
    ids: Set[int] = set()
    cur = scope.parent
    while cur is not None:
        ids.add(id(cur))
        cur = cur.parent
    return frozenset(ids)


def _single_builtin_atom(atoms: FrozenSet[_Atom]) -> Optional[str]:
    found: Optional[str] = None
    for tag, val in atoms:
        if tag == "builtin":
            if found is not None and found != val:
                return None
            found = val
        elif tag in ("def", "lambda", "class", "other", "mod", "self"):
            return None
    return found


def _call_pos_offset(layout: _FnParamLayout, func_node: ast.expr, recv_is_class: bool) -> int:
    if not layout.is_method or layout.is_static:
        return 0
    if isinstance(func_node, ast.Name):
        return 1 if layout.is_ctor else 0
    if isinstance(func_node, ast.Attribute):
        if recv_is_class and not layout.is_classmethod:
            return 0
        return 1
    return 1


def _map_call_arg_to_params(layout: _FnParamLayout, call: ast.Call, pos_offset: int) -> List[Tuple[ast.expr, Set[str]]]:
    """将调用点的每个实参映射到被调函数可能落入的形参名集合。"""
    mapped: List[Tuple[ast.expr, Set[str]]] = []
    starred_seen = False
    pos_index = pos_offset
    for arg in call.args:
        if isinstance(arg, ast.Starred):
            starred_seen = True
            slots = set(layout.pos_params[pos_index:])
            if layout.vararg is not None:
                slots.add(layout.vararg)
            if slots:
                mapped.append((arg.value, slots))
            continue
        if starred_seen:
            slots = set(layout.pos_params[pos_index:])
            if layout.vararg is not None:
                slots.add(layout.vararg)
            if slots:
                mapped.append((arg, slots))
        else:
            if pos_index < len(layout.pos_params):
                mapped.append((arg, {layout.pos_params[pos_index]}))
            elif layout.vararg is not None:
                mapped.append((arg, {layout.vararg}))
            pos_index += 1
    named_params = set(layout.pos_params) | layout.kwonly_params
    for kw in call.keywords:
        if kw.arg is not None:
            if kw.arg in named_params:
                mapped.append((kw.value, {kw.arg}))
            elif layout.kwarg is not None:
                mapped.append((kw.value, {layout.kwarg}))
        else:
            slots = set(named_params)
            if layout.kwarg is not None:
                slots.add(layout.kwarg)
            if slots:
                mapped.append((kw.value, slots))
    return mapped


def _collect_prescan_fns(
    tree: ast.Module, scopes: Dict[int, Scope], tc_ifs: Dict[int, bool]
) -> Tuple[
    Dict[int, Tuple[ast.AST, Scope, _FnParamLayout]],
    Dict[Tuple[int, str], Set[int]],
    Dict[str, Set[int]],
    Set[str],
    Set[str],
]:
    fn_nodes: Dict[int, Tuple[ast.AST, Scope, _FnParamLayout]] = {}
    scope_defs: Dict[Tuple[int, str], Set[int]] = defaultdict(set)
    methods_by_name: Dict[str, Set[int]] = defaultdict(set)
    reduce_names: Set[str] = set()
    functools_mods: Set[str] = set()

    def collect_stmts(stmts: Sequence[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.If):
                if id(stmt) not in tc_ifs:
                    collect_expr(stmt.test)
                for arm in runtime_if_branches(stmt, tc_ifs):
                    collect_stmts(arm)
            elif isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    if alias.name == "functools":
                        functools_mods.add(alias.asname or "functools")
            elif isinstance(stmt, ast.ImportFrom):
                if stmt.level == 0 and stmt.module == "functools":
                    for alias in stmt.names:
                        if alias.name == "reduce":
                            reduce_names.add(alias.asname or "reduce")
            elif isinstance(stmt, FUNCTION_NODES):
                fn_id = id(stmt)
                fn_scope = scopes[fn_id]
                owner = fn_scope.parent
                assert owner is not None
                layout = _fn_param_layout(stmt, owner.kind == CLASS)
                fn_nodes[fn_id] = (stmt, fn_scope, layout)
                scope_defs[(id(owner), stmt.name)].add(fn_id)
                if owner.kind == CLASS:
                    methods_by_name[stmt.name].add(fn_id)
                for outer_expr in _signature_outer_nodes(stmt):
                    collect_expr(outer_expr)
                collect_stmts(stmt.body)
            elif isinstance(stmt, ast.ClassDef):
                for expr in [*stmt.decorator_list, *stmt.bases, *(kw.value for kw in stmt.keywords)]:
                    collect_expr(expr)
                collect_stmts(stmt.body)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                collect_expr(stmt.iter)
                collect_stmts(stmt.body)
                collect_stmts(stmt.orelse)
            elif isinstance(stmt, ast.While):
                collect_expr(stmt.test)
                collect_stmts(stmt.body)
                if not is_always_true_test(stmt.test):
                    collect_stmts(stmt.orelse)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    collect_expr(item.context_expr)
                collect_stmts(stmt.body)
            elif isinstance(stmt, ast.Try):
                collect_stmts(stmt.body)
                for handler in stmt.handlers:
                    if handler.type is not None:
                        collect_expr(handler.type)
                    collect_stmts(handler.body)
                collect_stmts(stmt.orelse)
                collect_stmts(stmt.finalbody)
            else:
                for child in ast.iter_child_nodes(stmt):
                    collect_expr(child)

    def collect_expr(node: ast.AST) -> None:
        if isinstance(node, ast.Lambda):
            fn_id = id(node)
            fn_scope = scopes[fn_id]
            fn_nodes[fn_id] = (node, fn_scope, _fn_param_layout(node, False))
            for outer_expr in _signature_outer_nodes(node):
                collect_expr(outer_expr)
            collect_expr(node.body)
            return
        for child in ast.iter_child_nodes(node):
            collect_expr(child)

    collect_stmts(tree.body)
    return fn_nodes, scope_defs, methods_by_name, reduce_names, functools_mods


class _FnParamScanner:
    """单函数形参调用与转发扫描器。"""

    def __init__(
        self,
        fn_id: int,
        fn_scope: Scope,
        layout: _FnParamLayout,
        fn_nodes: Dict[int, Tuple[ast.AST, Scope, _FnParamLayout]],
        scope_defs: Dict[Tuple[int, str], Set[int]],
        methods_by_name: Dict[str, Set[int]],
        reduce_names: Set[str],
        functools_mods: Set[str],
        tc_ifs: Dict[int, bool],
        direct_called: Dict[int, Set[str]],
        reverse_edges: Dict[Tuple[int, str], Set[Tuple[int, str]]],
    ) -> None:
        self.fn_id = fn_id
        self.fn_scope = fn_scope
        self.layout = layout
        self.fn_nodes = fn_nodes
        self.scope_defs = scope_defs
        self.methods_by_name = methods_by_name
        self.reduce_names = reduce_names
        self.functools_mods = functools_mods
        self.tc_ifs = tc_ifs
        self.direct_called = direct_called
        self.reverse_edges = reverse_edges

        all_params: Set[str] = set(layout.pos_params) | set(layout.kwonly_params)
        if layout.vararg is not None:
            all_params.add(layout.vararg)
        if layout.kwarg is not None:
            all_params.add(layout.kwarg)
        self.alias_map: Dict[str, Set[str]] = {p: {p} for p in all_params}
        self.lazy_map: Dict[str, Set[str]] = {}

    def _unshadowed_builtin(self, expr: ast.expr, names: FrozenSet[str]) -> Optional[str]:
        if isinstance(expr, ast.Name) and expr.id in names and self.fn_scope.binding_scope(expr.id) is None:
            return expr.id
        if (
            isinstance(expr, ast.Attribute)
            and expr.attr in names
            and isinstance(expr.value, ast.Name)
            and expr.value.id == "builtins"
        ):
            return expr.attr
        return None

    def _is_reduce_call(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name) and expr.id in self.reduce_names:
            return True
        return (
            isinstance(expr, ast.Attribute)
            and expr.attr == "reduce"
            and isinstance(expr.value, ast.Name)
            and expr.value.id in self.functools_mods
        )

    def _expr_params(self, expr: ast.expr) -> Set[str]:
        if isinstance(expr, ast.Name):
            return set(self.alias_map.get(expr.id, ()))
        if isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Name):
            if expr.value.id in (self.layout.vararg, self.layout.kwarg):
                return set(self.alias_map.get(expr.value.id, ()))
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "get"
            and isinstance(expr.func.value, ast.Name)
            and expr.func.value.id == self.layout.kwarg
            and self.layout.kwarg is not None
        ):
            return {self.layout.kwarg}
        if isinstance(expr, ast.IfExp):
            return self._expr_params(expr.body) | self._expr_params(expr.orelse)
        if isinstance(expr, ast.NamedExpr):
            return self._expr_params(expr.value)
        return set()

    def _expr_lazy(self, expr: ast.expr) -> Set[str]:
        if isinstance(expr, ast.Name):
            return set(self.lazy_map.get(expr.id, ()))
        if isinstance(expr, ast.Call):
            bname = self._unshadowed_builtin(expr.func, _LAZY_CREATORS | frozenset({"iter"}))
            if bname in ("map", "filter") and expr.args:
                res: Set[str] = set()
                if not isinstance(expr.args[0], ast.Starred):
                    res.update(self._expr_params(expr.args[0]))
                for extra in expr.args[1:]:
                    if not isinstance(extra, ast.Starred):
                        res.update(self._expr_lazy(extra))
                return res
            if bname == "iter" and not expr.keywords and not any(isinstance(a, ast.Starred) for a in expr.args):
                if len(expr.args) == 2:
                    return self._expr_params(expr.args[0])
                if len(expr.args) == 1:
                    return self._expr_lazy(expr.args[0])
            if bname in ("enumerate", "zip", "reversed"):
                res = set()
                for extra in expr.args:
                    if not isinstance(extra, ast.Starred):
                        res.update(self._expr_lazy(extra))
                return res
        if isinstance(expr, ast.IfExp):
            return self._expr_lazy(expr.body) | self._expr_lazy(expr.orelse)
        if isinstance(expr, ast.NamedExpr):
            return self._expr_lazy(expr.value)
        return set()

    def _bind_target(self, target: ast.AST, pset: Set[str], lset: Set[str]) -> None:
        if isinstance(target, ast.Name):
            if pset:
                self.alias_map.setdefault(target.id, set()).update(pset)
            if lset:
                self.lazy_map.setdefault(target.id, set()).update(lset)
        elif isinstance(target, (ast.Tuple, ast.List)):
            if pset:
                for elt in target.elts:
                    self._bind_target(elt, pset, set())
        elif isinstance(target, ast.Starred):
            self._bind_target(target.value, pset, set())

    def _scan_call(self, node: ast.Call) -> None:
        self.scan_expr(node.func)
        for arg in node.args:
            self.scan_expr(arg)
        for kw in node.keywords:
            self.scan_expr(kw.value)
        self.direct_called[self.fn_id].update(self._expr_params(node.func))
        if self._unshadowed_builtin(node.func, _INSPECTION_BUILTINS | _LAZY_CREATORS) is not None:
            return
        if (
            self._unshadowed_builtin(node.func, frozenset({"iter"})) == "iter"
            and len(node.args) in (1, 2)
            and not node.keywords
            and not any(isinstance(a, ast.Starred) for a in node.args)
        ):
            return
        consumer = self._unshadowed_builtin(node.func, _LAZY_CONSUMERS)
        if consumer is not None:
            if node.args and not isinstance(node.args[0], ast.Starred):
                if consumer not in ("min", "max") or len(node.args) == 1:
                    self.direct_called[self.fn_id].update(self._expr_lazy(node.args[0]))
            if consumer in _KEY_HO_BUILTINS:
                for kw in node.keywords:
                    if kw.arg == "key":
                        self.direct_called[self.fn_id].update(self._expr_params(kw.value))
            return
        if self._is_reduce_call(node.func):
            if len(node.args) >= 1 and not isinstance(node.args[0], ast.Starred):
                self.direct_called[self.fn_id].update(self._expr_params(node.args[0]))
            if len(node.args) >= 2 and not isinstance(node.args[1], ast.Starred):
                self.direct_called[self.fn_id].update(self._expr_lazy(node.args[1]))
            return
        if isinstance(node.func, ast.Attribute) and node.func.attr == "sort":
            for kw in node.keywords:
                if kw.arg == "key":
                    self.direct_called[self.fn_id].update(self._expr_params(kw.value))
        callees: Set[int] = set()
        if isinstance(node.func, ast.Name):
            bound = self.fn_scope.binding_scope(node.func.id)
            if bound is not None:
                callees.update(self.scope_defs.get((id(bound), node.func.id), ()))
        elif isinstance(node.func, ast.Attribute):
            callees.update(self.methods_by_name.get(node.func.attr, ()))
        for callee_id in callees:
            callee_layout = self.fn_nodes[callee_id][2]
            pos_off = _call_pos_offset(callee_layout, node.func, recv_is_class=False)
            for arg_expr, dst_slots in _map_call_arg_to_params(callee_layout, node, pos_off):
                src_ps = self._expr_params(arg_expr)
                if not src_ps:
                    continue
                for dst_p in dst_slots:
                    for src_p in src_ps:
                        self.reverse_edges[(callee_id, dst_p)].add((self.fn_id, src_p))

    def scan_expr(self, node: ast.AST) -> None:
        if isinstance(node, (*FUNCTION_NODES, ast.ClassDef, ast.Lambda)):
            return
        if isinstance(node, ast.NamedExpr):
            self.scan_expr(node.value)
            self._bind_target(node.target, self._expr_params(node.value), self._expr_lazy(node.value))
            return
        if isinstance(node, (ast.Starred, ast.YieldFrom)):
            if node.value is not None:
                self.scan_expr(node.value)
                self.direct_called[self.fn_id].update(self._expr_lazy(node.value))
            return
        if isinstance(node, COMPREHENSION_NODES):
            for gen in node.generators:
                self.scan_expr(gen.iter)
                self.direct_called[self.fn_id].update(self._expr_lazy(gen.iter))
                iter_ps = self._expr_params(gen.iter)
                if iter_ps:
                    self._bind_target(gen.target, iter_ps, set())
                for cond in gen.ifs:
                    self.scan_expr(cond)
            if isinstance(node, ast.DictComp):
                self.scan_expr(node.key)
                self.scan_expr(node.value)
            else:
                self.scan_expr(node.elt)
            return
        if isinstance(node, ast.Call):
            self._scan_call(node)
            return
        for child in ast.iter_child_nodes(node):
            self.scan_expr(child)

    def scan_stmts(self, stmts: Sequence[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (*FUNCTION_NODES, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.If):
                if id(stmt) not in self.tc_ifs:
                    self.scan_expr(stmt.test)
                for arm in runtime_if_branches(stmt, self.tc_ifs):
                    self.scan_stmts(arm)
            elif isinstance(stmt, ast.Assign):
                self.scan_expr(stmt.value)
                ps = self._expr_params(stmt.value)
                ls = self._expr_lazy(stmt.value)
                for target in stmt.targets:
                    self._bind_target(target, ps, ls)
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    self.scan_expr(stmt.value)
                    self._bind_target(stmt.target, self._expr_params(stmt.value), self._expr_lazy(stmt.value))
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                self.scan_expr(stmt.iter)
                self.direct_called[self.fn_id].update(self._expr_lazy(stmt.iter))
                iter_ps = self._expr_params(stmt.iter)
                if (
                    not iter_ps
                    and isinstance(stmt.iter, ast.Call)
                    and isinstance(stmt.iter.func, ast.Attribute)
                    and stmt.iter.func.attr == "values"
                    and isinstance(stmt.iter.func.value, ast.Name)
                    and stmt.iter.func.value.id == self.layout.kwarg
                    and self.layout.kwarg is not None
                ):
                    iter_ps = {self.layout.kwarg}
                if iter_ps:
                    self._bind_target(stmt.target, iter_ps, set())
                self.scan_stmts(stmt.body)
                self.scan_stmts(stmt.orelse)
            elif isinstance(stmt, ast.While):
                self.scan_expr(stmt.test)
                self.scan_stmts(stmt.body)
                if not is_always_true_test(stmt.test):
                    self.scan_stmts(stmt.orelse)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    self.scan_expr(item.context_expr)
                self.scan_stmts(stmt.body)
            elif isinstance(stmt, ast.Try):
                self.scan_stmts(stmt.body)
                for handler in stmt.handlers:
                    if handler.type is not None:
                        self.scan_expr(handler.type)
                    self.scan_stmts(handler.body)
                self.scan_stmts(stmt.orelse)
                self.scan_stmts(stmt.finalbody)
            else:
                for child in ast.iter_child_nodes(stmt):
                    self.scan_expr(child)


def _prescan_called_params(
    tree: ast.Module, scopes: Dict[int, Scope], tc_ifs: Dict[int, bool]
) -> Tuple[Dict[int, FrozenSet[str]], Dict[int, _FnParamLayout]]:
    """预扫仓内函数/lambda 实际调用或转发给被调用形参槽的形参名集合。"""
    fn_nodes, scope_defs, methods_by_name, reduce_names, functools_mods = _collect_prescan_fns(tree, scopes, tc_ifs)
    direct_called: Dict[int, Set[str]] = defaultdict(set)
    reverse_edges: Dict[Tuple[int, str], Set[Tuple[int, str]]] = defaultdict(set)

    for fn_id, (fn_node, fn_scope, layout) in fn_nodes.items():
        if not (layout.pos_params or layout.kwonly_params or layout.vararg or layout.kwarg):
            continue
        scanner = _FnParamScanner(
            fn_id,
            fn_scope,
            layout,
            fn_nodes,
            scope_defs,
            methods_by_name,
            reduce_names,
            functools_mods,
            tc_ifs,
            direct_called,
            reverse_edges,
        )
        if isinstance(fn_node, ast.Lambda):
            scanner.scan_expr(fn_node.body)
        else:
            assert isinstance(fn_node, FUNCTION_NODES)
            scanner.scan_stmts(fn_node.body)

    called: Dict[int, Set[str]] = {fid: set(ps) for fid, ps in direct_called.items()}
    worklist: List[Tuple[int, str]] = [(fid, p) for fid, ps in called.items() for p in ps]
    while worklist:
        pair = worklist.pop()
        for caller_id, src_p in reverse_edges.get(pair, ()):
            bucket = called.setdefault(caller_id, set())
            if src_p not in bucket:
                bucket.add(src_p)
                worklist.append((caller_id, src_p))

    layouts = {fid: item[2] for fid, item in fn_nodes.items()}
    return {fid: frozenset(ps) for fid, ps in called.items() if ps}, layouts


class _LayoutBuilder:
    def __init__(
        self,
        rel: str,
        lines: Tuple[str, ...],
        scopes: Dict[int, Scope],
        tc_ifs: Dict[int, bool],
        record_quals: Dict[Tuple[str, int, str], str],
        called_params: Dict[int, FrozenSet[str]],
        fn_layouts: Dict[int, _FnParamLayout],
    ) -> None:
        self.rel = rel
        self.lines = lines
        self.scopes = scopes
        self.tc_ifs = tc_ifs
        self.record_quals = record_quals
        self.called_params = called_params
        self.fn_layouts = fn_layouts

        self.raw_defs: Dict[Span2D, Tuple[Scope, bool, str, str, int]] = {}
        self.same_scope_quals: Dict[Tuple[int, str], Set[str]] = defaultdict(set)
        self.def_fn_by_span: Dict[Span2D, int] = {}
        self.class_methods: Dict[int, Dict[str, List[int]]] = defaultdict(lambda: defaultdict(list))
        self.all_methods: Dict[str, List[int]] = defaultdict(list)

        self.deferred_fns: Dict[int, _DeferredFn] = {}
        self.deferred_queue: List[int] = []

        self.env_stack: List[Tuple[Scope, _Env]] = []
        self.cur_fn_id: Optional[int] = None
        self.cur_exit_envs: List[_Env] = []
        self.try_return_stack: List[List[Tuple[_Env, Set[int]]]] = []
        self.except_acc_stack: List[Tuple[Scope, _Env]] = []
        self.with_raise_acc_stack: List[Tuple[Scope, List[_Env]]] = []
        self.loop_breaks: List[List[_Env]] = []
        self.loop_continues: List[List[_Env]] = []

        self.scope_exit_envs: Dict[int, _Env] = {}
        self.scope_global_additions: Dict[int, _Env] = defaultdict(dict)
        self.triggered_outer_envs: Dict[int, Dict[int, _Env]] = {}
        self.direct_edges: Dict[int, Set[int]] = defaultdict(set)
        self.free_call_refs: Dict[int, Set[Tuple[int, str]]] = defaultdict(set)
        self.attr_call_names: Dict[int, Set[str]] = defaultdict(set)

        self.pending_refs: Dict[Span2D, _PendingRef] = {}
        self.has_star_import = False

    def build(self, tree: ast.Module) -> _FileLayout:
        mod_scope = self.scopes[id(tree)]
        mod_env: _Env = {}
        self.env_stack.append((mod_scope, mod_env))
        end_env, _falls = self._visit_block(tree.body, mod_scope, mod_env, "", "<module>")
        self.env_stack.pop()
        self.scope_exit_envs[id(mod_scope)] = end_env

        idx = 0
        while idx < len(self.deferred_queue):
            fn_id = self.deferred_queue[idx]
            idx += 1
            self._walk_deferred(self.deferred_fns[fn_id])

        for scope_id, additions in self.scope_global_additions.items():
            dst = self.scope_exit_envs.setdefault(scope_id, {})
            _merge_env_into(dst, additions)

        self._propagate_triggered_envs()
        return _FileLayout(
            lines=self.lines,
            defs_by_span=self._build_defs(),
            ref_sites=self._finalize_refs(),
            has_star_import=self.has_star_import,
        )

    def _build_defs(self) -> Dict[Span2D, _DefEntry]:
        defs_by_span: Dict[Span2D, _DefEntry] = {}
        for name_span, (owner_scope, is_method, role, func_name, lineno) in self.raw_defs.items():
            qual = self.record_quals.get((self.rel, lineno, func_name))
            if qual is None:
                shared = self.same_scope_quals.get((id(owner_scope), func_name))
                if shared and len(shared) == 1:
                    qual = next(iter(shared))
            defs_by_span[name_span] = _DefEntry(
                rel=self.rel,
                name_span=name_span,
                owner_scope=owner_scope,
                is_method=is_method,
                role=role,
                func_name=func_name,
                qual=qual,
            )
        return defs_by_span

    def _finalize_refs(self) -> Dict[Span2D, _RefSite]:
        sites: Dict[Span2D, _RefSite] = {}
        for span, ref in self.pending_refs.items():
            atoms = ref.local_atoms
            if ref.bound_scope_id is not None and ref.lookup_name is not None:
                exit_env = self.scope_exit_envs.get(ref.bound_scope_id)
                if exit_env is not None:
                    atoms = atoms | exit_env.get(ref.lookup_name, _EMPTY_ATOMS)
                if ref.owner_fn_id is not None:
                    trig_env = self.triggered_outer_envs.get(ref.owner_fn_id, {}).get(ref.bound_scope_id)
                    if trig_env is not None:
                        atoms = atoms | trig_env.get(ref.lookup_name, _EMPTY_ATOMS)
            sites[span] = _RefSite(
                kind=ref.kind,
                name=ref.name,
                scope=ref.scope,
                source_qual=ref.source_qual,
                ctx_kind=ref.ctx_kind,
                atoms=atoms - _UNBOUND_SET,
            )
        return sites

    def _walk_deferred(self, info: _DeferredFn) -> None:
        node = info.node
        assert isinstance(node, (*FUNCTION_NODES, ast.Lambda))
        fn_env: _Env = {name: _OTHER_SET for name in _param_names(node.args)}
        if info.is_method and isinstance(node, FUNCTION_NODES) and not _is_staticmethod(node):
            positional = node.args.posonlyargs or node.args.args
            if positional:
                fn_env[positional[0].arg] = _SELF_SET

        prev_fn_id = self.cur_fn_id
        prev_exits = self.cur_exit_envs
        self.cur_fn_id = info.fn_id
        self.cur_exit_envs = []
        self.env_stack.append((info.scope, fn_env))
        if isinstance(node, ast.Lambda):
            self._visit_expr(node.body, info.scope, fn_env, info.prefix, info.body_qual)
            exit_envs = [self.env_stack[-1][1]]
        else:
            end_env, falls = self._visit_block(node.body, info.scope, fn_env, info.prefix, info.body_qual)
            exit_envs = list(self.cur_exit_envs)
            if falls or not exit_envs:
                exit_envs.append(end_env)
        self.env_stack.pop()
        self.scope_exit_envs[id(info.scope)] = _merge_envs(exit_envs)
        self.cur_fn_id = prev_fn_id
        self.cur_exit_envs = prev_exits

    def _propagate_triggered_envs(self) -> None:
        if not self.triggered_outer_envs:
            return
        ancestors_by_fn = {fn_id: _ancestor_scope_ids(info.scope) for fn_id, info in self.deferred_fns.items()}
        worklist = list(self.triggered_outer_envs.keys())
        in_worklist = set(worklist)
        while worklist:
            fn_id = worklist.pop()
            in_worklist.discard(fn_id)
            fn_outer = self.triggered_outer_envs.get(fn_id)
            if not fn_outer:
                continue
            callees = self._collect_propagation_callees(fn_id, fn_outer)
            for callee_id in callees:
                callee_ancestors = ancestors_by_fn.get(callee_id)
                if not callee_ancestors:
                    continue
                callee_outer = self.triggered_outer_envs.setdefault(callee_id, {})
                changed = False
                for scope_id, env in fn_outer.items():
                    if scope_id in callee_ancestors:
                        dst = callee_outer.setdefault(scope_id, {})
                        if _merge_env_into(dst, env):
                            changed = True
                if changed and callee_id not in in_worklist:
                    worklist.append(callee_id)
                    in_worklist.add(callee_id)

    def _collect_propagation_callees(self, fn_id: int, fn_outer: Dict[int, _Env]) -> Set[int]:
        callees: Set[int] = set(self.direct_edges.get(fn_id, ()))
        for method_name in self.attr_call_names.get(fn_id, ()):
            callees.update(self.all_methods.get(method_name, ()))
        for bound_id, name in self.free_call_refs.get(fn_id, ()):
            atoms = self.scope_exit_envs.get(bound_id, {}).get(name, _EMPTY_ATOMS)
            if bound_id in fn_outer:
                atoms = atoms | fn_outer[bound_id].get(name, _EMPTY_ATOMS)
            for tag, val in atoms:
                if tag == "def" and val in self.def_fn_by_span:
                    callees.add(self.def_fn_by_span[val])
                elif tag == "lambda" and val in self.deferred_fns:
                    callees.add(val)
                elif tag == "class":
                    for mname in _CTOR_METHODS:
                        callees.update(self.class_methods.get(val, {}).get(mname, ()))
        return callees

    def _stack_env_for(self, scope: Scope) -> Optional[_Env]:
        for stack_scope, stack_env in reversed(self.env_stack):
            if stack_scope is scope:
                return stack_env
        return None

    def _bind_name(self, scope: Scope, cur_env: _Env, name: str, atoms: FrozenSet[_Atom]) -> None:
        clean = atoms - _UNBOUND_SET
        bound = scope.binding_scope(name)
        if bound is None or bound is scope:
            cur_env[name] = clean
            return
        if scope.kind == COMPREHENSION:
            outer = self._stack_env_for(bound)
            if outer is not None:
                prev = outer.get(name)
                outer[name] = clean if prev is None else (prev | clean)
                return
        additions = frozenset(atom for atom in clean if atom[0] in ("def", "from", "mod", "lazy", "builtin"))
        if additions:
            dst = self.scope_global_additions[id(bound)]
            prev = dst.get(name)
            dst[name] = additions if prev is None else (prev | additions)

    def _delete_name(self, scope: Scope, cur_env: _Env, name: str) -> None:
        bound = scope.binding_scope(name)
        if bound is None or bound is scope:
            cur_env.pop(name, None)

    def _outer_atoms(self, bound_scope_id: int, name: str) -> FrozenSet[_Atom]:
        atoms = self.scope_exit_envs.get(bound_scope_id, {}).get(name, _EMPTY_ATOMS)
        if self.cur_fn_id is not None:
            trig_env = self.triggered_outer_envs.get(self.cur_fn_id, {}).get(bound_scope_id)
            if trig_env is not None:
                atoms = atoms | trig_env.get(name, _EMPTY_ATOMS)
        return atoms - _UNBOUND_SET

    def _lookup_scope_ref(
        self, name: str, scope: Scope, cur_env: Optional[_Env] = None
    ) -> Tuple[FrozenSet[_Atom], Optional[int]]:
        """统一名称查找原语：支持类体编译期局部归属与运行期 ``LOAD_NAME`` 回退模块作用域。"""
        bound = scope.binding_scope(name)
        if bound is None:
            return _EMPTY_ATOMS, None
        if bound is scope and scope.kind == CLASS:
            cls_env = cur_env if cur_env is not None else self._stack_env_for(scope)
            assert cls_env is not None
            raw = cls_env.get(name)
            if raw is not None and _UNBOUND_ATOM not in raw:
                return raw, None
            cls_atoms = (raw - _UNBOUND_SET) if raw is not None else _EMPTY_ATOMS
            mod_scope = scope.module_scope()
            mod_env = self._stack_env_for(mod_scope)
            if mod_env is not None:
                return cls_atoms | (mod_env.get(name, _EMPTY_ATOMS) - _UNBOUND_SET), None
            return cls_atoms, id(mod_scope)
        stack_env = cur_env if (bound is scope and cur_env is not None) else self._stack_env_for(bound)
        if stack_env is not None:
            return stack_env.get(name, _EMPTY_ATOMS) - _UNBOUND_SET, None
        return _EMPTY_ATOMS, id(bound)

    def _lookup_name_atoms(self, name: str, scope: Scope, cur_env: Optional[_Env] = None) -> FrozenSet[_Atom]:
        local_atoms, bound_scope_id = self._lookup_scope_ref(name, scope, cur_env)
        if bound_scope_id is not None:
            return local_atoms | self._outer_atoms(bound_scope_id, name)
        return local_atoms

    def _builtin_name(self, func: ast.expr, scope: Scope, cur_env: _Env) -> Optional[str]:
        if isinstance(func, ast.Name):
            bound = scope.binding_scope(func.id)
            if bound is None:
                return func.id
            if bound is scope and scope.kind == CLASS:
                raw = cur_env.get(func.id)
                if raw is not None and _UNBOUND_ATOM not in raw:
                    return None
                if raw is None:
                    mod_scope = scope.module_scope()
                    if mod_scope.binding_scope(func.id) is None:
                        return func.id
                    return _single_builtin_atom(self._lookup_name_atoms(func.id, scope, cur_env))
                return None
            return _single_builtin_atom(self._lookup_name_atoms(func.id, scope, cur_env))
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            atoms = self._lookup_name_atoms(func.value.id, scope, cur_env)
            if atoms == frozenset((("mod", "builtins"),)):
                return func.attr
            if atoms == frozenset((("mod", "functools"),)) and func.attr == "reduce":
                return "functools.reduce"
        return None

    def _atoms_to_targets(self, atoms: FrozenSet[_Atom], *, include_classes: bool) -> Set[int]:
        targets: Set[int] = set()
        for tag, val in atoms:
            if tag == "def" and val in self.def_fn_by_span:
                targets.add(self.def_fn_by_span[val])
            elif tag == "lambda" and val in self.deferred_fns:
                targets.add(val)
            elif include_classes and tag == "class":
                for mname in _CTOR_METHODS:
                    targets.update(self.class_methods.get(val, {}).get(mname, ()))
        return targets

    def _expr_atoms(self, node: ast.expr, scope: Scope, cur_env: _Env) -> FrozenSet[_Atom]:
        if isinstance(node, ast.Lambda):
            return frozenset((("lambda", id(node)),))
        if isinstance(node, ast.Name):
            atoms = self._lookup_name_atoms(node.id, scope, cur_env)
            return atoms if atoms else _OTHER_SET
        if isinstance(node, ast.IfExp):
            return self._expr_atoms(node.body, scope, cur_env) | self._expr_atoms(node.orelse, scope, cur_env)
        if isinstance(node, ast.NamedExpr):
            return self._expr_atoms(node.value, scope, cur_env)
        if isinstance(node, ast.Call):
            bname = self._builtin_name(node.func, scope, cur_env)
            if bname in ("map", "filter") and node.args:
                lazy: Set[_Atom] = set()
                first = node.args[0]
                if not isinstance(first, ast.Starred) and not (
                    bname == "filter" and isinstance(first, ast.Constant) and first.value is None
                ):
                    for fid in self._expr_callable_targets(first, scope, cur_env, include_classes=True):
                        lazy.add(("lazy", fid))
                for extra in node.args[1:]:
                    if not isinstance(extra, ast.Starred):
                        lazy.update(a for a in self._expr_atoms(extra, scope, cur_env) if a[0] == "lazy")
                return frozenset(lazy) if lazy else _OTHER_SET
            if bname == "iter" and not node.keywords and not any(isinstance(a, ast.Starred) for a in node.args):
                if len(node.args) == 2:
                    lazy = {
                        ("lazy", fid)
                        for fid in self._expr_callable_targets(node.args[0], scope, cur_env, include_classes=True)
                    }
                    return frozenset(lazy) if lazy else _OTHER_SET
                if len(node.args) == 1:
                    lazy = {a for a in self._expr_atoms(node.args[0], scope, cur_env) if a[0] == "lazy"}
                    return frozenset(lazy) if lazy else _OTHER_SET
            if bname in ("enumerate", "zip", "reversed"):
                lazy = set()
                for extra in node.args:
                    if not isinstance(extra, ast.Starred):
                        lazy.update(a for a in self._expr_atoms(extra, scope, cur_env) if a[0] == "lazy")
                return frozenset(lazy) if lazy else _OTHER_SET
        return _OTHER_SET

    def _expr_callable_targets(self, node: ast.expr, scope: Scope, cur_env: _Env, *, include_classes: bool) -> Set[int]:
        if isinstance(node, ast.Name):
            return self._resolve_name_targets(node.id, scope, cur_env, include_classes=include_classes)
        if isinstance(node, ast.Lambda):
            return {id(node)} if id(node) in self.deferred_fns else set()
        if isinstance(node, ast.Attribute):
            return self._resolve_attr_targets(node, scope, cur_env)
        if isinstance(node, ast.IfExp):
            return self._expr_callable_targets(
                node.body, scope, cur_env, include_classes=include_classes
            ) | self._expr_callable_targets(node.orelse, scope, cur_env, include_classes=include_classes)
        if isinstance(node, ast.NamedExpr):
            return self._expr_callable_targets(node.value, scope, cur_env, include_classes=include_classes)
        return set()

    def _collect_escaped_fns(self, expr: ast.expr, scope: Scope, cur_env: _Env) -> Set[int]:
        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            out: Set[int] = set()
            for elt in expr.elts:
                inner = elt.value if isinstance(elt, ast.Starred) else elt
                out.update(self._collect_escaped_fns(inner, scope, cur_env))
            return out
        if isinstance(expr, ast.Dict):
            out = set()
            for val in expr.values:
                out.update(self._collect_escaped_fns(val, scope, cur_env))
            return out
        if isinstance(expr, ast.IfExp):
            return self._collect_escaped_fns(expr.body, scope, cur_env) | self._collect_escaped_fns(
                expr.orelse, scope, cur_env
            )
        if isinstance(expr, ast.NamedExpr):
            return self._collect_escaped_fns(expr.value, scope, cur_env)
        return self._expr_callable_targets(expr, scope, cur_env, include_classes=False)

    def _record_except_snapshot(self, scope: Scope, env: _Env) -> None:
        if not self.except_acc_stack:
            return
        acc_scope, acc_env = self.except_acc_stack[-1]
        if acc_scope is scope:
            _accumulate_env(acc_env, env, track_unbound=acc_scope.kind == CLASS)
        elif scope.kind == COMPREHENSION:
            outer_env = self._stack_env_for(acc_scope)
            if outer_env is not None:
                _accumulate_env(acc_env, outer_env, track_unbound=acc_scope.kind == CLASS)

    def _record_with_raise_snapshot(self, scope: Scope, env: _Env) -> None:
        if not self.with_raise_acc_stack:
            return
        acc_scope, snaps = self.with_raise_acc_stack[-1]
        if acc_scope is scope:
            if not snaps or snaps[-1] != env:
                snaps.append(dict(env))
        elif scope.kind == COMPREHENSION:
            outer_env = self._stack_env_for(acc_scope)
            if outer_env is not None and (not snaps or snaps[-1] != outer_env):
                snaps.append(dict(outer_env))

    def _consume_iter_atoms(self, atoms: FrozenSet[_Atom]) -> None:
        for tag, val in atoms:
            if tag == "lazy" and val in self.deferred_fns:
                self._trigger_fn(val)

    def _consume_iter_expr(self, expr: ast.expr, scope: Scope, cur_env: _Env) -> None:
        self._consume_iter_atoms(self._expr_atoms(expr, scope, cur_env))

    def _iter_element_atoms(self, iter_node: ast.expr, scope: Scope, cur_env: _Env) -> FrozenSet[_Atom]:
        if isinstance(iter_node, (ast.Tuple, ast.List, ast.Set)):
            atoms: Set[_Atom] = set()
            for elt in iter_node.elts:
                if isinstance(elt, ast.Starred):
                    atoms.update(_OTHER_SET)
                else:
                    atoms.update(self._expr_atoms(elt, scope, cur_env))
            return frozenset(atoms) if atoms else _OTHER_SET
        return _OTHER_SET

    def _record_ref(
        self,
        span: Optional[Span2D],
        kind: str,
        name: str,
        scope: Scope,
        source_qual: str,
        ctx_kind: str,
        lookup_name: Optional[str],
    ) -> None:
        if span is None:
            return
        bound_scope_id: Optional[int] = None
        local_atoms = _EMPTY_ATOMS
        if lookup_name is not None:
            local_atoms, bound_scope_id = self._lookup_scope_ref(lookup_name, scope)
        prev = self.pending_refs.get(span)
        if prev is not None:
            local_atoms = prev.local_atoms | local_atoms
            if bound_scope_id is None:
                bound_scope_id = prev.bound_scope_id
        self.pending_refs[span] = _PendingRef(
            kind=kind,
            name=name,
            scope=scope,
            source_qual=source_qual,
            ctx_kind=ctx_kind,
            owner_fn_id=self.cur_fn_id,
            bound_scope_id=bound_scope_id,
            lookup_name=lookup_name,
            local_atoms=local_atoms,
        )

    def _trigger_fn(self, target_fn_id: int) -> None:
        info = self.deferred_fns.get(target_fn_id)
        if info is None:
            return
        ancestors = _ancestor_scope_ids(info.scope)
        for stack_scope, stack_env in self.env_stack:
            if id(stack_scope) in ancestors:
                dst = self.triggered_outer_envs.setdefault(target_fn_id, {}).setdefault(id(stack_scope), {})
                _merge_env_into(dst, stack_env)
        if self.cur_fn_id is not None:
            self.direct_edges[self.cur_fn_id].add(target_fn_id)

    def _resolve_name_targets(self, name: str, scope: Scope, cur_env: _Env, *, include_classes: bool) -> Set[int]:
        local_atoms, bound_scope_id = self._lookup_scope_ref(name, scope, cur_env)
        atoms = local_atoms
        if bound_scope_id is not None:
            if self.cur_fn_id is not None:
                self.free_call_refs[self.cur_fn_id].add((bound_scope_id, name))
            atoms = atoms | self._outer_atoms(bound_scope_id, name)
        return self._atoms_to_targets(atoms, include_classes=include_classes)

    def _resolve_attr_targets(self, node: ast.Attribute, scope: Scope, cur_env: _Env) -> Set[int]:
        targets: Set[int] = set()
        if isinstance(node.value, ast.Name):
            recv_atoms = self._lookup_name_atoms(node.value.id, scope, cur_env)
            class_ids = [val for tag, val in recv_atoms if tag == "class"]
            for cid in class_ids:
                targets.update(self.class_methods.get(cid, {}).get(node.attr, ()))
            if targets:
                return targets
        targets.update(self.all_methods.get(node.attr, ()))
        if self.cur_fn_id is not None:
            self.attr_call_names[self.cur_fn_id].add(node.attr)
        return targets

    def _visit_block(
        self, stmts: Sequence[ast.stmt], scope: Scope, cur_env: _Env, prefix: str, source_qual: str
    ) -> Tuple[_Env, bool]:
        env = cur_env
        for stmt in stmts:
            self.env_stack[-1] = (scope, env)
            self._record_except_snapshot(scope, env)
            env, falls = self._visit_stmt(stmt, scope, env, prefix, source_qual)
            self.env_stack[-1] = (scope, env)
            if not falls:
                return env, False
            self._record_except_snapshot(scope, env)
        return env, True

    def _visit_stmt(
        self, stmt: ast.stmt, scope: Scope, cur_env: _Env, prefix: str, source_qual: str
    ) -> Tuple[_Env, bool]:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            self._record_with_raise_snapshot(scope, cur_env)
            self._visit_import(stmt, scope, cur_env)
            return cur_env, True
        if isinstance(stmt, FUNCTION_NODES):
            self._visit_function(stmt, scope, cur_env, prefix, source_qual)
            return cur_env, True
        if isinstance(stmt, ast.ClassDef):
            self._visit_class(stmt, scope, cur_env, prefix, source_qual)
            return cur_env, True
        if isinstance(stmt, ast.Assign):
            self._visit_expr(stmt.value, scope, cur_env, prefix, source_qual)
            rhs_atoms = self._expr_atoms(stmt.value, scope, cur_env)
            for target in stmt.targets:
                if isinstance(target, (ast.Tuple, ast.List, ast.Attribute, ast.Subscript)):
                    self._record_with_raise_snapshot(scope, cur_env)
                self._assign_target(target, scope, cur_env, prefix, source_qual, rhs_atoms)
                self._record_except_snapshot(scope, cur_env)
            return cur_env, True
        if isinstance(stmt, ast.AnnAssign):
            self._visit_expr(stmt.annotation, scope, cur_env, prefix, source_qual)
            if stmt.value is not None:
                self._visit_expr(stmt.value, scope, cur_env, prefix, source_qual)
                rhs_atoms = self._expr_atoms(stmt.value, scope, cur_env)
                if isinstance(stmt.target, (ast.Attribute, ast.Subscript)):
                    self._record_with_raise_snapshot(scope, cur_env)
                self._assign_target(stmt.target, scope, cur_env, prefix, source_qual, rhs_atoms)
            else:
                self._visit_ann_target_without_value(stmt.target, scope, cur_env, prefix, source_qual)
            return cur_env, True
        if isinstance(stmt, ast.AugAssign):
            self._record_with_raise_snapshot(scope, cur_env)
            self._visit_aug_assign(stmt, scope, cur_env, prefix, source_qual)
            return cur_env, True
        if isinstance(stmt, ast.Delete):
            self._record_with_raise_snapshot(scope, cur_env)
            for target in stmt.targets:
                self._delete_target(target, scope, cur_env, prefix, source_qual)
                self._record_except_snapshot(scope, cur_env)
            return cur_env, True
        if isinstance(stmt, ast.If):
            return self._visit_if(stmt, scope, cur_env, prefix, source_qual)
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            self._record_with_raise_snapshot(scope, cur_env)
            return self._visit_for(stmt, scope, cur_env, prefix, source_qual)
        if isinstance(stmt, ast.While):
            return self._visit_while(stmt, scope, cur_env, prefix, source_qual)
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            return self._visit_with(stmt, scope, cur_env, prefix, source_qual)
        if isinstance(stmt, ast.Try):
            return self._visit_try(stmt, scope, cur_env, prefix, source_qual)
        if isinstance(stmt, ast.Return):
            escaped: Set[int] = set()
            if stmt.value is not None:
                self._visit_expr(stmt.value, scope, cur_env, prefix, source_qual)
                escaped = self._collect_escaped_fns(stmt.value, scope, cur_env)
            if self.try_return_stack:
                self.try_return_stack[-1].append((dict(cur_env), escaped))
            else:
                for fn_id in escaped:
                    self._trigger_fn(fn_id)
                self.cur_exit_envs.append(dict(cur_env))
            return cur_env, False
        if isinstance(stmt, ast.Raise):
            if stmt.exc is not None:
                self._visit_expr(stmt.exc, scope, cur_env, prefix, source_qual)
            if stmt.cause is not None:
                self._visit_expr(stmt.cause, scope, cur_env, prefix, source_qual)
            self._record_with_raise_snapshot(scope, cur_env)
            self._record_except_snapshot(scope, cur_env)
            return cur_env, False
        if isinstance(stmt, ast.Break):
            if self.loop_breaks:
                self.loop_breaks[-1].append(dict(cur_env))
            return cur_env, False
        if isinstance(stmt, ast.Continue):
            if self.loop_continues:
                self.loop_continues[-1].append(dict(cur_env))
            return cur_env, False
        if isinstance(stmt, ast.Expr):
            self._visit_expr(stmt.value, scope, cur_env, prefix, source_qual)
        elif isinstance(stmt, ast.Assert):
            self._record_with_raise_snapshot(scope, cur_env)
            self._visit_expr(stmt.test, scope, cur_env, prefix, source_qual)
            if stmt.msg is not None:
                self._visit_expr(stmt.msg, scope, cur_env, prefix, source_qual)
        return cur_env, True

    def _visit_import(self, node: ast.AST, scope: Scope, cur_env: _Env) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    self._bind_name(scope, cur_env, alias.asname, frozenset((("mod", alias.name),)))
                else:
                    head = alias.name.split(".")[0]
                    self._bind_name(scope, cur_env, head, frozenset((("mod", head),)))
            return
        assert isinstance(node, ast.ImportFrom)
        mod_name = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                if scope.kind == MODULE:
                    self.has_star_import = True
            else:
                bound_name = alias.asname or alias.name
                atoms: Set[_Atom] = {("from", alias.name)}
                if node.level == 0 and mod_name == "functools" and alias.name == "reduce":
                    atoms.add(("builtin", "functools.reduce"))
                elif node.level == 0 and mod_name == "builtins":
                    atoms.add(("builtin", alias.name))
                self._bind_name(scope, cur_env, bound_name, frozenset(atoms))

    def _visit_function(self, node: ast.AST, scope: Scope, cur_env: _Env, prefix: str, source_qual: str) -> None:
        assert isinstance(node, FUNCTION_NODES)
        name_span = identifier_span_utf16(self.lines, node)
        assert name_span is not None
        is_method = scope.kind == CLASS
        role = _def_role(node, is_method)
        self.raw_defs[name_span] = (scope, is_method, role, node.name, node.lineno)
        self.def_fn_by_span[name_span] = id(node)
        direct_qual = self.record_quals.get((self.rel, node.lineno, node.name))
        if direct_qual is not None:
            self.same_scope_quals[(id(scope), node.name)].add(direct_qual)
        body_qual = direct_qual if direct_qual is not None else f"{self.rel}::{prefix}{node.name}"

        for outer_node in _signature_outer_nodes(node):
            self._visit_expr(outer_node, scope, cur_env, prefix, source_qual)
        dec_targets: Set[int] = set()
        for dec in node.decorator_list:
            dec_targets.update(self._trigger_decorator(dec, scope, cur_env))

        fn_id = id(node)
        fn_scope = self.scopes[fn_id]
        if fn_id not in self.deferred_fns:
            self.deferred_fns[fn_id] = _DeferredFn(
                fn_id=fn_id,
                node=node,
                scope=fn_scope,
                prefix=f"{prefix}{node.name}.<locals>.",
                body_qual=body_qual,
                is_method=is_method,
            )
            self.deferred_queue.append(fn_id)
            if is_method and isinstance(scope.node, ast.ClassDef):
                self.class_methods[id(scope.node)][node.name].append(fn_id)
                self.all_methods[node.name].append(fn_id)

        self._bind_name(scope, cur_env, node.name, frozenset((("def", name_span),)))
        for tid in dec_targets:
            exec_params = self.called_params.get(tid)
            layout = self.fn_layouts.get(tid)
            if not exec_params or layout is None:
                continue
            pos_off = 1 if (layout.is_method and not layout.is_static) else 0
            first_param = layout.pos_params[pos_off] if pos_off < len(layout.pos_params) else layout.vararg
            if first_param is not None and first_param in exec_params:
                self._trigger_fn(fn_id)
                break

    def _visit_class(self, node: ast.ClassDef, scope: Scope, cur_env: _Env, prefix: str, source_qual: str) -> None:
        for expr in [*node.decorator_list, *node.bases, *(kw.value for kw in node.keywords)]:
            self._visit_expr(expr, scope, cur_env, prefix, source_qual)
        for dec in node.decorator_list:
            self._trigger_decorator(dec, scope, cur_env)

        cls_scope = self.scopes[id(node)]
        cls_env: _Env = {}
        self.env_stack.append((cls_scope, cls_env))
        end_cls_env, _falls = self._visit_block(node.body, cls_scope, cls_env, f"{prefix}{node.name}.", source_qual)
        self.env_stack.pop()
        self.scope_exit_envs[id(cls_scope)] = end_cls_env
        self._bind_name(scope, cur_env, node.name, frozenset((("class", id(node)),)))

    def _trigger_decorator(self, dec: ast.expr, scope: Scope, cur_env: _Env) -> Set[int]:
        targets: Set[int] = set()
        if isinstance(dec, ast.Name):
            targets = self._resolve_name_targets(dec.id, scope, cur_env, include_classes=True)
        elif isinstance(dec, ast.Attribute):
            targets = self._resolve_attr_targets(dec, scope, cur_env)
        for fn_id in targets:
            self._trigger_fn(fn_id)
        return targets

    def _assign_target(
        self,
        target: ast.AST,
        scope: Scope,
        cur_env: _Env,
        prefix: str,
        source_qual: str,
        atoms: FrozenSet[_Atom],
    ) -> None:
        if isinstance(target, ast.Name):
            self._bind_name(scope, cur_env, target.id, atoms)
        elif isinstance(target, ast.Attribute):
            receiver = target.value.id if isinstance(target.value, ast.Name) else None
            self._record_ref(
                identifier_span_utf16(self.lines, target), "attr", target.attr, scope, source_qual, "store", receiver
            )
            self._visit_expr(target.value, scope, cur_env, prefix, source_qual)
        elif isinstance(target, ast.Subscript):
            self._visit_expr(target.value, scope, cur_env, prefix, source_qual)
            self._visit_expr(target.slice, scope, cur_env, prefix, source_qual)
        elif isinstance(target, (ast.Tuple, ast.List)):
            self._consume_iter_atoms(atoms)
            for elt in target.elts:
                self._assign_target(elt, scope, cur_env, prefix, source_qual, _OTHER_SET)
        elif isinstance(target, ast.Starred):
            self._assign_target(target.value, scope, cur_env, prefix, source_qual, _OTHER_SET)

    def _visit_ann_target_without_value(
        self, target: ast.AST, scope: Scope, cur_env: _Env, prefix: str, source_qual: str
    ) -> None:
        if isinstance(target, ast.Attribute):
            self._visit_expr(target.value, scope, cur_env, prefix, source_qual)
        elif isinstance(target, ast.Subscript):
            self._visit_expr(target.value, scope, cur_env, prefix, source_qual)
            self._visit_expr(target.slice, scope, cur_env, prefix, source_qual)

    def _visit_aug_assign(
        self, stmt: ast.AugAssign, scope: Scope, cur_env: _Env, prefix: str, source_qual: str
    ) -> None:
        target = stmt.target
        if isinstance(target, ast.Attribute):
            receiver = target.value.id if isinstance(target.value, ast.Name) else None
            self._record_ref(
                identifier_span_utf16(self.lines, target), "attr", target.attr, scope, source_qual, "aug", receiver
            )
            self._visit_expr(target.value, scope, cur_env, prefix, source_qual)
            self._visit_expr(stmt.value, scope, cur_env, prefix, source_qual)
        elif isinstance(target, ast.Name):
            self._record_ref(
                identifier_span_utf16(self.lines, target), "name", target.id, scope, source_qual, "load", target.id
            )
            self._visit_expr(stmt.value, scope, cur_env, prefix, source_qual)
            self._bind_name(scope, cur_env, target.id, _OTHER_SET)
        elif isinstance(target, ast.Subscript):
            self._visit_expr(target.value, scope, cur_env, prefix, source_qual)
            self._visit_expr(target.slice, scope, cur_env, prefix, source_qual)
            self._visit_expr(stmt.value, scope, cur_env, prefix, source_qual)
        else:
            self._visit_expr(stmt.value, scope, cur_env, prefix, source_qual)

    def _delete_target(self, target: ast.AST, scope: Scope, cur_env: _Env, prefix: str, source_qual: str) -> None:
        if isinstance(target, ast.Name):
            self._delete_name(scope, cur_env, target.id)
        elif isinstance(target, ast.Attribute):
            receiver = target.value.id if isinstance(target.value, ast.Name) else None
            self._record_ref(
                identifier_span_utf16(self.lines, target), "attr", target.attr, scope, source_qual, "del", receiver
            )
            self._visit_expr(target.value, scope, cur_env, prefix, source_qual)
        elif isinstance(target, ast.Subscript):
            self._visit_expr(target.value, scope, cur_env, prefix, source_qual)
            self._visit_expr(target.slice, scope, cur_env, prefix, source_qual)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                self._delete_target(elt, scope, cur_env, prefix, source_qual)

    def _visit_if(self, stmt: ast.If, scope: Scope, cur_env: _Env, prefix: str, source_qual: str) -> Tuple[_Env, bool]:
        if id(stmt) in self.tc_ifs:
            (run_arm,) = runtime_if_branches(stmt, self.tc_ifs)
            return self._visit_block(run_arm, scope, cur_env, prefix, source_qual)
        self._visit_expr(stmt.test, scope, cur_env, prefix, source_qual)
        branches = runtime_if_branches(stmt, self.tc_ifs)
        falling: List[_Env] = []
        for arm in branches:
            branch_env = dict(cur_env)
            self.env_stack[-1] = (scope, branch_env)
            end_env, falls = self._visit_block(arm, scope, branch_env, prefix, source_qual)
            if falls:
                falling.append(end_env)
        if not falling:
            return cur_env, False
        return _merge_envs(falling, track_unbound=scope.kind == CLASS), True

    def _visit_loop(
        self,
        body: Sequence[ast.stmt],
        orelse: Sequence[ast.stmt],
        scope: Scope,
        cur_env: _Env,
        prefix: str,
        source_qual: str,
        *,
        for_target: Optional[ast.AST] = None,
        for_iter_atoms: FrozenSet[_Atom] = _EMPTY_ATOMS,
        for_elem_atoms: FrozenSet[_Atom] = _OTHER_SET,
        while_test: Optional[ast.expr] = None,
    ) -> Tuple[_Env, bool]:
        track_unbound = scope.kind == CLASS
        before = dict(cur_env)

        def run_iter(entry_env: _Env) -> Tuple[_Env, _Env, bool, List[_Env], List[_Env]]:
            head_env = dict(entry_env)
            self.env_stack[-1] = (scope, head_env)
            if while_test is not None:
                self._visit_expr(while_test, scope, head_env, prefix, source_qual)
            if for_iter_atoms:
                self._consume_iter_atoms(for_iter_atoms)
            body_env = dict(head_env)
            self.env_stack[-1] = (scope, body_env)
            if for_target is not None:
                self._assign_target(for_target, scope, body_env, prefix, source_qual, for_elem_atoms)
                self._record_except_snapshot(scope, body_env)
            self.loop_breaks.append([])
            self.loop_continues.append([])
            end_env, falls = self._visit_block(body, scope, body_env, prefix, source_qual)
            return head_env, end_env, falls, self.loop_breaks.pop(), self.loop_continues.pop()

        loop_entry = dict(before)
        all_breaks: List[_Env] = []
        while True:
            head_env, end_env, falls, breaks, conts = run_iter(loop_entry)
            all_breaks.extend(breaks)
            back_sources = [loop_entry, *conts]
            if falls:
                back_sources.append(end_env)
            next_entry = _merge_envs(back_sources, track_unbound=track_unbound)
            if next_entry == loop_entry:
                break
            loop_entry = next_entry

        always_true = while_test is not None and is_always_true_test(while_test)
        after_envs = list(all_breaks)
        if not always_true:
            no_break_env = dict(head_env)
            self.env_stack[-1] = (scope, no_break_env)
            else_env, else_falls = self._visit_block(orelse, scope, no_break_env, prefix, source_qual)
            if else_falls:
                after_envs.append(else_env)
        if not after_envs:
            return before, False
        return _merge_envs(after_envs, track_unbound=track_unbound), True

    def _visit_for(
        self, stmt: ast.AST, scope: Scope, cur_env: _Env, prefix: str, source_qual: str
    ) -> Tuple[_Env, bool]:
        assert isinstance(stmt, (ast.For, ast.AsyncFor))
        self._visit_expr(stmt.iter, scope, cur_env, prefix, source_qual)
        iter_atoms = self._expr_atoms(stmt.iter, scope, cur_env)
        elem_atoms = self._iter_element_atoms(stmt.iter, scope, cur_env)
        return self._visit_loop(
            stmt.body,
            stmt.orelse,
            scope,
            cur_env,
            prefix,
            source_qual,
            for_target=stmt.target,
            for_iter_atoms=iter_atoms,
            for_elem_atoms=elem_atoms,
        )

    def _visit_while(
        self, stmt: ast.While, scope: Scope, cur_env: _Env, prefix: str, source_qual: str
    ) -> Tuple[_Env, bool]:
        return self._visit_loop(stmt.body, stmt.orelse, scope, cur_env, prefix, source_qual, while_test=stmt.test)

    def _visit_with(
        self, stmt: ast.AST, scope: Scope, cur_env: _Env, prefix: str, source_qual: str
    ) -> Tuple[_Env, bool]:
        assert isinstance(stmt, (ast.With, ast.AsyncWith))
        raise_snaps: List[_Env] = []
        pushed = False
        for item in stmt.items:
            self._visit_expr(item.context_expr, scope, cur_env, prefix, source_qual)
            if not pushed:
                self.with_raise_acc_stack.append((scope, raise_snaps))
                pushed = True
            if item.optional_vars is not None:
                if isinstance(item.optional_vars, (ast.Tuple, ast.List, ast.Attribute, ast.Subscript)):
                    self._record_with_raise_snapshot(scope, cur_env)
                self._assign_target(item.optional_vars, scope, cur_env, prefix, source_qual, _OTHER_SET)
                self._record_except_snapshot(scope, cur_env)
        end_env, falls = self._visit_block(stmt.body, scope, cur_env, prefix, source_qual)
        if pushed:
            self.with_raise_acc_stack.pop()
        if raise_snaps:
            if falls:
                merged = _merge_envs([end_env, *raise_snaps], track_unbound=scope.kind == CLASS)
                return merged, True
            return _merge_envs(raise_snaps, track_unbound=scope.kind == CLASS), True
        return end_env, falls

    def _run_finally_transform(
        self,
        finalbody: Sequence[ast.stmt],
        scope: Scope,
        entry_env: _Env,
        prefix: str,
        source_qual: str,
    ) -> Tuple[_Env, bool]:
        """在指定入口环境上求值 ``finally`` 块以获得精确转换后的后继环境，不重复发射 ``finally`` 自身跳出。"""
        saved_exits = self.cur_exit_envs
        saved_try_returns = self.try_return_stack
        saved_breaks = self.loop_breaks
        saved_conts = self.loop_continues
        saved_except_acc = self.except_acc_stack
        saved_with_acc = self.with_raise_acc_stack
        self.cur_exit_envs = []
        self.try_return_stack = []
        self.loop_breaks = []
        self.loop_continues = []
        self.except_acc_stack = []
        self.with_raise_acc_stack = []
        try:
            work_env = dict(entry_env)
            self.env_stack[-1] = (scope, work_env)
            return self._visit_block(finalbody, scope, work_env, prefix, source_qual)
        finally:
            self.cur_exit_envs = saved_exits
            self.try_return_stack = saved_try_returns
            self.loop_breaks = saved_breaks
            self.loop_continues = saved_conts
            self.except_acc_stack = saved_except_acc
            self.with_raise_acc_stack = saved_with_acc

    def _visit_try(
        self, stmt: ast.Try, scope: Scope, cur_env: _Env, prefix: str, source_qual: str
    ) -> Tuple[_Env, bool]:
        track_unbound = scope.kind == CLASS
        has_finally = bool(stmt.finalbody)
        if has_finally:
            self.try_return_stack.append([])
            if self.loop_breaks:
                self.loop_breaks.append([])
                self.loop_continues.append([])

        body_exc_env: _Env = dict(cur_env)
        self.except_acc_stack.append((scope, body_exc_env))
        body_env = dict(cur_env)
        self.env_stack[-1] = (scope, body_env)
        body_env, body_falls = self._visit_block(stmt.body, scope, body_env, prefix, source_qual)
        self.except_acc_stack.pop()
        try_abrupt = dict(body_exc_env)

        finally_abrupt_env: Optional[_Env] = None
        if has_finally:
            finally_abrupt_env = dict(try_abrupt)
            self.except_acc_stack.append((scope, finally_abrupt_env))
        else:
            self._record_except_snapshot(scope, try_abrupt)

        falling: List[_Env] = []
        if body_falls:
            else_env = dict(body_env)
            self.env_stack[-1] = (scope, else_env)
            else_end, else_falls = self._visit_block(stmt.orelse, scope, else_env, prefix, source_qual)
            if else_falls:
                falling.append(else_end)

        for handler in stmt.handlers:
            h_env = dict(try_abrupt)
            self.env_stack[-1] = (scope, h_env)
            if handler.type is not None:
                self._visit_expr(handler.type, scope, h_env, prefix, source_qual)
            if handler.name:
                self._bind_name(scope, h_env, handler.name, _OTHER_SET)
            h_end, h_falls = self._visit_block(handler.body, scope, h_env, prefix, source_qual)
            if h_falls:
                falling.append(h_end)

        if has_finally:
            self.except_acc_stack.pop()

        post_falls = bool(falling)
        post_env = _merge_envs(falling, track_unbound=track_unbound) if post_falls else try_abrupt
        if not has_finally:
            return post_env, post_falls

        assert finally_abrupt_env is not None
        abrupt_env = finally_abrupt_env
        try_returns = self.try_return_stack.pop()
        try_breaks: List[_Env] = []
        try_conts: List[_Env] = []
        if self.loop_breaks:
            try_breaks = self.loop_breaks.pop()
            try_conts = self.loop_continues.pop()

        # Step A: 在异常与正常合并入口上分析 finally 内部引用及 finally 自身的提前退出
        final_entries: List[_Env] = [abrupt_env]
        if post_falls:
            final_entries.append(post_env)
        if try_returns:
            final_entries.extend(r_env for r_env, _ in try_returns)
        if try_breaks:
            final_entries.extend(try_breaks)
        if try_conts:
            final_entries.extend(try_conts)
        final_entry = _merge_envs(final_entries, track_unbound=track_unbound)
        self.env_stack[-1] = (scope, dict(final_entry))
        final_end, final_falls = self._visit_block(stmt.finalbody, scope, self.env_stack[-1][1], prefix, source_qual)

        # Step B: 将未捕获异常与提前跳转经 finally 转换后再向外层传播
        if self.except_acc_stack and self.except_acc_stack[-1][0] is scope:
            abrupt_after, abrupt_falls = (
                (final_end, final_falls)
                if abrupt_env == final_entry
                else self._run_finally_transform(stmt.finalbody, scope, abrupt_env, prefix, source_qual)
            )
            if abrupt_falls:
                self._record_except_snapshot(scope, abrupt_after)

        if try_returns:
            ret_entry = _merge_envs([r_env for r_env, _ in try_returns], track_unbound=track_unbound)
            if ret_entry == final_entry:
                ret_after, ret_falls = final_end, final_falls
            else:
                ret_after, ret_falls = self._run_finally_transform(
                    stmt.finalbody, scope, ret_entry, prefix, source_qual
                )
            if ret_falls:
                all_escaped: Set[int] = set()
                for _, escaped in try_returns:
                    all_escaped.update(escaped)
                if self.try_return_stack:
                    self.try_return_stack[-1].append((dict(ret_after), all_escaped))
                else:
                    self.env_stack[-1] = (scope, ret_after)
                    for fn_id in all_escaped:
                        self._trigger_fn(fn_id)
                    self.cur_exit_envs.append(dict(ret_after))

        if try_breaks:
            brk_entry = _merge_envs(try_breaks, track_unbound=track_unbound)
            brk_after, brk_falls = (
                (final_end, final_falls)
                if brk_entry == final_entry
                else self._run_finally_transform(stmt.finalbody, scope, brk_entry, prefix, source_qual)
            )
            if brk_falls:
                self.loop_breaks[-1].append(dict(brk_after))

        if try_conts:
            cont_entry = _merge_envs(try_conts, track_unbound=track_unbound)
            cont_after, cont_falls = (
                (final_end, final_falls)
                if cont_entry == final_entry
                else self._run_finally_transform(stmt.finalbody, scope, cont_entry, prefix, source_qual)
            )
            if cont_falls:
                self.loop_continues[-1].append(dict(cont_after))

        # 正常落出后继环境仅由正常落出的 post_env 经 finally 转换得到
        if not post_falls:
            return final_end, False
        if post_env == final_entry:
            return final_end, final_falls
        post_after, post_final_falls = self._run_finally_transform(stmt.finalbody, scope, post_env, prefix, source_qual)
        return post_after, post_final_falls

    def _visit_expr(self, node: ast.AST, scope: Scope, cur_env: _Env, prefix: str, source_qual: str) -> None:
        if self.with_raise_acc_stack and isinstance(
            node,
            (
                ast.Call,
                ast.Subscript,
                ast.Attribute,
                ast.BinOp,
                ast.UnaryOp,
                ast.Compare,
                ast.Yield,
                ast.YieldFrom,
                ast.Await,
            ),
        ):
            self._record_with_raise_snapshot(scope, cur_env)
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                self._record_ref(
                    identifier_span_utf16(self.lines, node), "name", node.id, scope, source_qual, "load", node.id
                )
        elif isinstance(node, ast.Attribute):
            ctx_kind = (
                "load" if isinstance(node.ctx, ast.Load) else ("del" if isinstance(node.ctx, ast.Del) else "store")
            )
            receiver = node.value.id if isinstance(node.value, ast.Name) else None
            self._record_ref(
                identifier_span_utf16(self.lines, node), "attr", node.attr, scope, source_qual, ctx_kind, receiver
            )
            self._visit_expr(node.value, scope, cur_env, prefix, source_qual)
        elif isinstance(node, ast.Call):
            self._visit_call(node, scope, cur_env, prefix, source_qual)
        elif isinstance(node, ast.Lambda):
            self._visit_lambda(node, scope, cur_env, prefix, source_qual)
        elif isinstance(node, COMPREHENSION_NODES):
            self._visit_comprehension(node, scope, cur_env, prefix, source_qual)
        elif isinstance(node, ast.Starred):
            self._visit_expr(node.value, scope, cur_env, prefix, source_qual)
            self._consume_iter_expr(node.value, scope, cur_env)
        elif isinstance(node, ast.YieldFrom):
            self._visit_expr(node.value, scope, cur_env, prefix, source_qual)
            self._consume_iter_expr(node.value, scope, cur_env)
        elif isinstance(node, ast.NamedExpr):
            self._visit_expr(node.value, scope, cur_env, prefix, source_qual)
            rhs_atoms = self._expr_atoms(node.value, scope, cur_env)
            self._bind_name(scope, cur_env, node.target.id, rhs_atoms)
            self._record_except_snapshot(scope, cur_env)
        elif isinstance(node, ast.IfExp):
            self._visit_expr(node.test, scope, cur_env, prefix, source_qual)
            body_env = dict(cur_env)
            self.env_stack[-1] = (scope, body_env)
            self._visit_expr(node.body, scope, body_env, prefix, source_qual)
            else_env = dict(cur_env)
            self.env_stack[-1] = (scope, else_env)
            self._visit_expr(node.orelse, scope, else_env, prefix, source_qual)
            merged = _merge_envs((body_env, else_env), track_unbound=scope.kind == CLASS)
            cur_env.clear()
            cur_env.update(merged)
            self.env_stack[-1] = (scope, cur_env)
        elif isinstance(node, ast.BoolOp):
            self._visit_expr(node.values[0], scope, cur_env, prefix, source_qual)
            for value in node.values[1:]:
                branch_env = dict(cur_env)
                self.env_stack[-1] = (scope, branch_env)
                self._visit_expr(value, scope, branch_env, prefix, source_qual)
                merged = _merge_envs((cur_env, branch_env), track_unbound=scope.kind == CLASS)
                cur_env.clear()
                cur_env.update(merged)
                self.env_stack[-1] = (scope, cur_env)
        else:
            for child in ast.iter_child_nodes(node):
                self._visit_expr(child, scope, cur_env, prefix, source_qual)

    def _visit_call(self, node: ast.Call, scope: Scope, cur_env: _Env, prefix: str, source_qual: str) -> None:
        self._visit_expr(node.func, scope, cur_env, prefix, source_qual)
        for arg in node.args:
            self._visit_expr(arg, scope, cur_env, prefix, source_qual)
        for kw in node.keywords:
            self._visit_expr(kw.value, scope, cur_env, prefix, source_qual)

        bname = self._builtin_name(node.func, scope, cur_env)
        if bname in _INSPECTION_BUILTINS or bname in _LAZY_CREATORS:
            return
        if (
            bname == "iter"
            and len(node.args) in (1, 2)
            and not node.keywords
            and not any(isinstance(a, ast.Starred) for a in node.args)
        ):
            return
        if bname in _LAZY_CONSUMERS:
            if node.args and not isinstance(node.args[0], ast.Starred):
                if bname not in ("min", "max") or len(node.args) == 1:
                    self._consume_iter_expr(node.args[0], scope, cur_env)
            if bname in _KEY_HO_BUILTINS:
                for kw in node.keywords:
                    if kw.arg == "key":
                        for fid in self._expr_callable_targets(kw.value, scope, cur_env, include_classes=True):
                            self._trigger_fn(fid)
            return
        if bname == "functools.reduce":
            if len(node.args) >= 1 and not isinstance(node.args[0], ast.Starred):
                for fid in self._expr_callable_targets(node.args[0], scope, cur_env, include_classes=True):
                    self._trigger_fn(fid)
            if len(node.args) >= 2 and not isinstance(node.args[1], ast.Starred):
                self._consume_iter_expr(node.args[1], scope, cur_env)
            return

        if isinstance(node.func, ast.Attribute) and node.func.attr == "sort":
            for kw in node.keywords:
                if kw.arg == "key":
                    for fid in self._expr_callable_targets(kw.value, scope, cur_env, include_classes=True):
                        self._trigger_fn(fid)

        callee_targets = self._expr_callable_targets(node.func, scope, cur_env, include_classes=True)
        recv_is_class = False
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            recv_atoms = self._lookup_name_atoms(node.func.value.id, scope, cur_env)
            recv_is_class = bool(recv_atoms) and all(a[0] == "class" for a in recv_atoms)

        for callee_id in callee_targets:
            self._trigger_fn(callee_id)
            exec_params = self.called_params.get(callee_id)
            layout = self.fn_layouts.get(callee_id)
            if not exec_params or layout is None:
                continue
            pos_off = _call_pos_offset(layout, node.func, recv_is_class=recv_is_class)
            for arg_expr, dst_slots in _map_call_arg_to_params(layout, node, pos_off):
                if dst_slots & exec_params:
                    for fid in self._expr_callable_targets(arg_expr, scope, cur_env, include_classes=False):
                        self._trigger_fn(fid)

    def _visit_lambda(self, node: ast.Lambda, scope: Scope, cur_env: _Env, prefix: str, source_qual: str) -> None:
        label = lambda_label(node)
        body_qual = self.record_quals.get((self.rel, node.lineno, label), f"{self.rel}::{prefix}{label}")
        for outer_node in _signature_outer_nodes(node):
            self._visit_expr(outer_node, scope, cur_env, prefix, source_qual)
        fn_id = id(node)
        if fn_id not in self.deferred_fns:
            self.deferred_fns[fn_id] = _DeferredFn(
                fn_id=fn_id,
                node=node,
                scope=self.scopes[fn_id],
                prefix=f"{prefix}{label}.<locals>.",
                body_qual=body_qual,
                is_method=False,
            )
            self.deferred_queue.append(fn_id)

    def _visit_comprehension(self, node: ast.AST, scope: Scope, cur_env: _Env, prefix: str, source_qual: str) -> None:
        assert isinstance(node, COMPREHENSION_NODES)
        gen0_iter = node.generators[0].iter
        self._visit_expr(gen0_iter, scope, cur_env, prefix, source_qual)
        self._consume_iter_expr(gen0_iter, scope, cur_env)
        gen0_elem = self._iter_element_atoms(gen0_iter, scope, cur_env)
        comp_scope = self.scopes[id(node)]
        comp_env: _Env = {}
        self.env_stack.append((comp_scope, comp_env))
        for index, gen in enumerate(node.generators):
            if index:
                self._visit_expr(gen.iter, comp_scope, comp_env, prefix, source_qual)
                self._consume_iter_expr(gen.iter, comp_scope, comp_env)
                elem_atoms = self._iter_element_atoms(gen.iter, comp_scope, comp_env)
            else:
                elem_atoms = gen0_elem
            self._assign_target(gen.target, comp_scope, comp_env, prefix, source_qual, elem_atoms)
            for cond in gen.ifs:
                self._visit_expr(cond, comp_scope, comp_env, prefix, source_qual)
        if isinstance(node, ast.DictComp):
            self._visit_expr(node.key, comp_scope, comp_env, prefix, source_qual)
            self._visit_expr(node.value, comp_scope, comp_env, prefix, source_qual)
        else:
            self._visit_expr(node.elt, comp_scope, comp_env, prefix, source_qual)
        _, final_comp_env = self.env_stack.pop()
        _merge_env_into(self.scope_exit_envs.setdefault(id(comp_scope), {}), final_comp_env)


def _collect_file_layout(repo_root: str, rel: str, record_quals: Dict[Tuple[str, int, str], str]) -> _FileLayout:
    """每文件通过共享 ``source_ast.parse_source`` 准入一次，产出定义表与流敏感引用表。"""
    with open(rel_join(repo_root, rel), encoding="utf-8") as handle:
        text = handle.read()
    parsed = parse_source(text, rel)
    scopes = build_scopes(parsed.tree)
    called_params, fn_layouts = _prescan_called_params(parsed.tree, scopes, parsed.tc_ifs)
    return _LayoutBuilder(
        rel,
        parsed.lines,
        scopes,
        parsed.tc_ifs,
        record_quals,
        called_params,
        fn_layouts,
    ).build(parsed.tree)


def _get_layout(
    repo_root: str,
    rel: str,
    record_quals: Dict[Tuple[str, int, str], str],
    layout_cache: Dict[str, _FileLayout],
) -> _FileLayout:
    layout = layout_cache.get(rel)
    if layout is None:
        layout = _collect_file_layout(repo_root, rel, record_quals)
        layout_cache[rel] = layout
    return layout


def _register_doc_definitions(
    path: str,
    doc: Dict,
    layout: _FileLayout,
    defs_by_symbol: Dict[_SymbolKey, List[_DefEntry]],
    seen_defs: Dict[_SymbolKey, Set[Tuple[str, Span2D]]],
    allowed_keys: Optional[Set[_SymbolKey]] = None,
) -> None:
    encoding = _position_encoding(doc)
    for occ in doc.get("occurrences") or ():
        symbol = str(occ.get("symbol") or "")
        if not symbol:
            continue
        sym_key = _symbol_key(path, symbol)
        if allowed_keys is not None and sym_key not in allowed_keys:
            continue
        span = _occ_span(occ, encoding, layout.lines)
        if span is None:
            continue
        entry = layout.defs_by_span.get(span)
        if entry is None:
            continue
        loc = (entry.rel, entry.name_span)
        if loc not in seen_defs[sym_key]:
            seen_defs[sym_key].add(loc)
            defs_by_symbol[sym_key].append(entry)


def _bind_definitions(
    repo_root: str,
    docs: Sequence[Dict],
    record_quals: Dict[Tuple[str, int, str], str],
    record_files: Set[str],
    layout_cache: Dict[str, _FileLayout],
) -> Dict[_SymbolKey, List[_DefEntry]]:
    defs_by_symbol: Dict[_SymbolKey, List[_DefEntry]] = defaultdict(list)
    seen_defs: Dict[_SymbolKey, Set[Tuple[str, Span2D]]] = defaultdict(set)
    for doc in docs:
        path = _path(doc)
        if path not in record_files:
            continue
        layout = _get_layout(repo_root, path, record_quals, layout_cache)
        _register_doc_definitions(path, doc, layout, defs_by_symbol, seen_defs)
    tracked = {key: entries for key, entries in defs_by_symbol.items() if any(e.qual is not None for e in entries)}
    if not tracked:
        return {}
    tracked_keys = set(tracked)
    for doc in docs:
        path = _path(doc)
        if path in record_files:
            continue
        occurrences = doc.get("occurrences") or ()
        if not any(_symbol_key(path, str(occ.get("symbol") or "")) in tracked_keys for occ in occurrences):
            continue
        layout = _get_layout(repo_root, path, record_quals, layout_cache)
        _register_doc_definitions(path, doc, layout, tracked, seen_defs, allowed_keys=tracked_keys)
    return tracked


def _match_bare_name(
    path: str, site: _RefSite, layout: _FileLayout, candidates: Sequence[_DefEntry]
) -> List[_DefEntry]:
    bound = site.scope.binding_scope(site.name)
    if bound is None or (
        bound is site.scope
        and site.scope.kind == CLASS
        and not site.atoms
        and site.scope.module_scope().binding_scope(site.name) is None
    ):
        if not layout.has_star_import:
            return []
        return [d for d in candidates if d.owner_scope.kind == MODULE and d.func_name == site.name]
    if not site.atoms:
        return []
    def_spans = {atom[1] for atom in site.atoms if atom[0] == "def"}
    imported = {atom[1] for atom in site.atoms if atom[0] == "from"}
    if not def_spans and not imported:
        return []
    matched: List[_DefEntry] = []
    for entry in candidates:
        if entry.rel == path and entry.name_span in def_spans:
            matched.append(entry)
        elif imported and entry.owner_scope.kind == MODULE and entry.func_name in imported:
            matched.append(entry)
    return matched


def _match_attribute(site: _RefSite, candidates: Sequence[_DefEntry]) -> List[_DefEntry]:
    allowed_roles = _ATTR_ALLOWED_ROLES[site.ctx_kind]
    eligible = [
        d for d in candidates if d.owner_scope.kind != FUNCTION and d.func_name == site.name and d.role in allowed_roles
    ]
    if not eligible:
        return []
    has_method = any(d.is_method for d in eligible)
    has_module = any(not d.is_method for d in eligible)
    if has_method and has_module:
        if site.atoms and all(atom[0] == "mod" for atom in site.atoms):
            return [d for d in eligible if not d.is_method]
        if site.atoms == _SELF_SET:
            return [d for d in eligible if d.is_method]
    return eligible


def _resolve_target_quals(
    path: str, site: _RefSite, layout: _FileLayout, candidates: Sequence[_DefEntry]
) -> Tuple[str, ...]:
    if site.kind == "name":
        matched = _match_bare_name(path, site, layout, candidates)
    else:
        matched = _match_attribute(site, candidates)
    if not matched or any(entry.qual is None for entry in matched):
        return ()
    quals = {entry.qual for entry in matched if entry.qual is not None}
    if len(quals) == 1:
        return (next(iter(quals)),)
    # 属性增量赋值 `obj.prop += v` 同时调用同属性的 getter 与 setter（在生产索引中二者为不同限定名）。
    if site.kind == "attr" and site.ctx_kind == "aug":
        by_role: Dict[str, Set[str]] = defaultdict(set)
        for entry in matched:
            assert entry.qual is not None
            by_role[entry.role].add(entry.qual)
        if set(by_role) <= {"getter", "setter"} and all(len(qs) == 1 for qs in by_role.values()):
            return tuple(sorted(quals))
    return ()


def _collect_references(
    docs: Sequence[Dict],
    defs_by_symbol: Dict[_SymbolKey, List[_DefEntry]],
    layout_cache: Dict[str, _FileLayout],
    roles: CodeRoles,
) -> Dict[str, List[UsageEvidence]]:
    grouped: Dict[str, List[UsageEvidence]] = defaultdict(list)
    for doc in docs:
        path = _path(doc)
        layout = layout_cache.get(path)
        if layout is None:
            continue
        encoding = _position_encoding(doc)
        for occ in doc.get("occurrences") or ():
            if _roles(occ) & DEFINITION_ROLE:
                continue
            symbol = str(occ.get("symbol") or "")
            candidates = defs_by_symbol.get(_symbol_key(path, symbol))
            if not candidates:
                continue
            span = _occ_span(occ, encoding, layout.lines)
            if span is None or span in layout.defs_by_span:
                continue
            site = layout.ref_sites.get(span)
            if site is None:
                continue
            targets = _resolve_target_quals(path, site, layout, candidates)
            for target in targets:
                grouped[target].append(
                    UsageEvidence(
                        target=target,
                        source_rel=path,
                        line=span[0][0],
                        kind="scip_reference",
                        detail=symbol,
                        origin=roles.of(path),
                        source_qual=site.source_qual,
                    )
                )
    return dict(grouped)


def _symbol_key(path: str, symbol: str) -> _SymbolKey:
    return (path, symbol) if symbol.startswith("local ") else ("", symbol)


def _path(doc: Dict) -> str:
    return str(doc.get("relative_path") or doc.get("path") or "").replace("\\", "/")


def _roles(occ: Dict) -> int:
    return int(occ.get("symbol_roles") or occ.get("symbolRoles") or 0)
