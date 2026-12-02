"""V5 Module 2: Precision-Hardened Static Rules, Fixed Must-Dataflow, Ordered Effects & 7 High-SNR New Rules.

Output: `/tmp/aps_full_ast_audit/v5_static_precision.json`
100% read-only against `/Users/lurenxing/GitHub/----`; writes ONLY under `/tmp/aps_full_ast_audit/`.

Retires all V4 noise completely:
- NO E-3 (`mode_discard_heavy`)
- NO I-1 (`temp_attr_smuggling`)
- NO unconstrained J-1 (`constant_set_divergence`)
- NO request-scoped M #152 noise
- NO `NoneRelay` middle-default bloat (replaced by `v5_never_omitted_default`)
"""
from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from enum import Enum
from fractions import Fraction
from heapq import heappop, heappush
from typing import Any, Dict, FrozenSet, Hashable, Iterable, List, Optional, Sequence, Set, Tuple, Union

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import common  # noqa: E402

from core.models.calendar_periods import admit_periods  # noqa: E402
from core.services.scheduler.calendar.day_policy import DayPolicy, _dated_period_windows  # noqa: E402
from core.services.scheduler.calendar.engine import CalendarEngine  # noqa: E402
from core.services.scheduler.calendar.operator_shift import OperatorShiftCalendar  # noqa: E402
from tools.dead_code_usage.ast_nodes import FUNCTION_NODES, node_span  # noqa: E402
from tools.dead_code_usage.binder import Binding, Signature, bind, field_signature  # noqa: E402
from tools.dead_code_usage.imports import CLASS, DEF, EXTERNAL, MODULE, ModuleInfo  # noqa: E402
from tools.dead_code_usage.model import (  # noqa: E402
    CALL,
    CONSTRUCTOR,
    PROPERTY,
    AttributeSite,
    CodeRoles,
    Reference,
)
from tools.dead_code_usage.program import (  # noqa: E402
    GETTER,
    LAMBDA,
    STATIC,
    ClassInfo,
    FunctionInfo,
    Program,
)
from tools.dead_code_usage.reference_index import (  # noqa: E402
    ReferenceIndex,
    _callback_references,
    _definition,
    _order,
)
from tools.dead_code_usage.solver import (  # noqa: E402
    Solver,
    field_key,
    global_key,
    local_key,
    param_key,
)
from tools.dead_code_usage.values import (  # noqa: E402
    EMPTY,
    ClassObj,
    ExternalInst,
    Inst,
    ManySites,
    MapT,
    SeqT,
    Site,
    Tup,
    Values,
)
from tools.dead_code_usage.walker import Walker  # noqa: E402
from tools.path_roles import PRODUCTION, ROLES, TEST, iter_role_files, role_of  # noqa: E402

REPO_ROOT = common.REPO_ROOT
OUT_DIR = common.OUT_DIR
V4_CHANGED_FILES_PATH = os.path.join(OUT_DIR, "w1_w4_changed_files_v4.txt")


# ---------------------------------------------------------------------------
# Shared Helpers
# ---------------------------------------------------------------------------

def load_v4_changed_set() -> Set[str]:
    return common.load_w1_w4_changed_set()


def _subscript_slice(node: ast.Subscript) -> ast.AST:
    sl = node.slice
    if hasattr(ast, "Index") and isinstance(sl, ast.Index):  # pragma: no cover (py3.8)
        return sl.value  # type: ignore[attr-defined]
    return sl


def _const_str(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_const_none(node: Optional[ast.AST]) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _attr_chain(node: ast.AST) -> str:
    parts: List[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _cap_sources(items: Iterable[str], limit: int = 4) -> FrozenSet[str]:
    s = sorted(set(items))
    return frozenset(s[:limit])


def _node_span(node: ast.AST) -> Tuple[int, int, int, int]:
    return (
        getattr(node, "lineno", 0),
        getattr(node, "col_offset", 0),
        getattr(node, "end_lineno", getattr(node, "lineno", 0)) or getattr(node, "lineno", 0),
        getattr(node, "end_col_offset", getattr(node, "col_offset", 0)) or getattr(node, "col_offset", 0),
    )


def _walk_fn_body(fn: ast.AST) -> List[ast.AST]:
    """Walk all AST nodes in function body without entering nested functions/classes."""
    out: List[ast.AST] = []
    stack: List[ast.AST] = list(ast.iter_child_nodes(fn))
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        out.append(n)
        stack.extend(ast.iter_child_nodes(n))
    return out


def _walk_stmt_no_nested(stmt: ast.AST) -> List[ast.AST]:
    out: List[ast.AST] = []
    stack: List[ast.AST] = [stmt]
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        out.append(n)
        stack.extend(ast.iter_child_nodes(n))
    return out


def _names_in(node: ast.AST) -> Set[str]:
    res: Set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
            res.add(n.id)
    return res


def _assigned_names(target: ast.AST) -> Set[str]:
    res: Set[str] = set()
    for n in ast.walk(target):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            res.add(n.id)
    return res


def _fn_param_names(fn: ast.AST) -> Set[str]:
    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return set()
    args = fn.args
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg:
        names.add(args.vararg.arg)
    if args.kwarg:
        names.add(args.kwarg.arg)
    return names


def _short_default_repr(node: ast.AST) -> str:
    if isinstance(node, ast.Constant):
        return repr(node.value)
    if isinstance(node, ast.Tuple) and not node.elts:
        return "()"
    if isinstance(node, ast.List) and not node.elts:
        return "[]"
    if isinstance(node, ast.Dict) and not node.keys:
        return "{}"
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant):
        return f"-{node.operand.value!r}"
    if isinstance(node, (ast.Name, ast.Attribute)):
        return _attr_chain(node) or "expr"
    if isinstance(node, ast.Call):
        c = _attr_chain(node.func)
        return f"{c}(...)" if c else "call(...)"
    return type(node).__name__


MUTATING_METHODS = frozenset({
    "append", "extend", "insert", "pop", "popitem", "remove", "clear",
    "update", "setdefault", "sort", "reverse", "add", "discard",
})

IGNORED_GENERIC_METHODS = frozenset({
    "get", "items", "keys", "values", "update", "append", "extend", "pop", "popitem",
    "copy", "clear", "close", "format", "join", "split", "rsplit", "splitlines",
    "strip", "lstrip", "rstrip", "replace", "encode", "decode", "read", "write",
    "execute", "executemany", "executescript", "fetchall", "fetchone", "fetchmany",
    "commit", "rollback", "loads", "load", "dumps", "dump", "info", "warning",
    "error", "debug", "exception", "critical", "isoformat", "strftime", "startswith",
    "endswith", "lower", "upper", "casefold", "isdigit", "isnumeric", "isalpha",
    "add", "remove", "discard", "setdefault", "sort", "reverse", "count", "index",
    "find", "rfind", "match", "search", "sub", "fullmatch", "findall", "groups",
    "group", "total_seconds", "fromtimestamp", "now", "utcnow", "sleep", "exists",
    "is_file", "is_dir", "mkdir", "unlink", "stat", "lstat", "resolve", "with_suffix",
    "relative_to", "as_posix", "difference", "intersection", "union", "issubset",
    "issuperset", "title", "capitalize", "zfill", "center", "ljust", "rjust",
    "insert", "as_dict", "to_dict",
})


# ---------------------------------------------------------------------------
# 1. Explicit-TOP Must-Analysis Lattice (V5 Fixed M2)
# ---------------------------------------------------------------------------

class Nullability(Enum):
    NONE_ONLY = "NONE_ONLY"
    NON_NONE = "NON_NONE"
    MAYBE_NONE = "MAYBE_NONE"


def join_null(a: Nullability, b: Nullability) -> Nullability:
    if a == b:
        return a
    return Nullability.MAYBE_NONE


@dataclass(frozen=True)
class DictShape:
    must_keys: FrozenSet[str]
    may_keys: Optional[FrozenSet[str]]
    nonnull_keys: FrozenSet[str]
    provenance: FrozenSet[str]
    sources: FrozenSet[str] = frozenset()
    col_types: Tuple[Tuple[str, str], ...] = ()
    key_row_lists: Tuple[Tuple[str, RowListShape], ...] = ()

    def join(self, other: DictShape) -> DictShape:
        if self == other:
            return self
        must = self.must_keys & other.must_keys
        nonnull = (self.nonnull_keys & other.nonnull_keys) & must
        may = None if (self.may_keys is None or other.may_keys is None) else (self.may_keys | other.may_keys)
        prov = self.provenance | other.provenance
        srcs = _cap_sources(self.sources | other.sources)
        if self.col_types and other.col_types:
            m1 = dict(self.col_types)
            m2 = dict(other.col_types)
            ct = tuple(sorted((k, m1[k]) for k in must if k in m1 and m2.get(k) == m1[k]))
        else:
            ct = ()
        if self.key_row_lists and other.key_row_lists:
            r1 = dict(self.key_row_lists)
            r2 = dict(other.key_row_lists)
            krl = tuple(sorted((k, r1[k].join(r2[k])) for k in must if k in r1 and k in r2))
        else:
            krl = ()
        return DictShape(must, may, nonnull, prov, srcs, ct, krl)

    def row_list_for_key(self, key: str) -> Optional[RowListShape]:
        for k, rls in self.key_row_lists:
            if k == key:
                return rls
        return None

    def is_internal(self) -> bool:
        return bool(self.provenance) and self.provenance <= {"SqlRow", "Literal"}

    def is_sql(self) -> bool:
        return "SqlRow" in self.provenance

    def sql_type_of(self, key: str) -> str:
        for k, t in self.col_types:
            if k == key:
                return t
        return ""

    def with_set_key(self, key: str, val_non_none: bool) -> DictShape:
        must = self.must_keys | {key}
        may = None if self.may_keys is None else (self.may_keys | {key})
        nonnull = (self.nonnull_keys | {key}) if val_non_none else (self.nonnull_keys - {key})
        return DictShape(must, may, nonnull, self.provenance, self.sources, self.col_types)

    def with_dynamic_set(self, val_non_none: bool) -> DictShape:
        nonnull = self.nonnull_keys if val_non_none else frozenset()
        return DictShape(self.must_keys, None, nonnull, self.provenance, self.sources, self.col_types)

    def with_deleted_key(self, key: Optional[str]) -> DictShape:
        if key is None:
            return DictShape(frozenset(), self.may_keys, frozenset(), self.provenance, self.sources, ())
        must = self.must_keys - {key}
        nonnull = self.nonnull_keys - {key}
        ct = tuple((k, t) for k, t in self.col_types if k != key)
        return DictShape(must, self.may_keys, nonnull, self.provenance, self.sources, ct)

    def with_update(self, other: Optional[DictShape]) -> DictShape:
        if other is None:
            return DictShape(self.must_keys, None, frozenset(), self.provenance, self.sources, ())
        must = self.must_keys | other.must_keys
        may = None if (self.may_keys is None or other.may_keys is None) else (self.may_keys | other.may_keys)
        if other.may_keys is None:
            nonnull = other.nonnull_keys
        else:
            overwritten_maybe_null = other.may_keys - other.nonnull_keys
            nonnull = (self.nonnull_keys - overwritten_maybe_null) | other.nonnull_keys
        prov = self.provenance | other.provenance
        srcs = _cap_sources(self.sources | other.sources)
        ct_map = dict(self.col_types)
        ct_map.update(dict(other.col_types))
        ct = tuple(sorted((k, v) for k, v in ct_map.items() if k in must))
        return DictShape(must, may, nonnull, prov, srcs, ct)


@dataclass(frozen=True)
class RowListShape:
    elem_shape: DictShape

    def join(self, other: RowListShape) -> RowListShape:
        return RowListShape(self.elem_shape.join(other.elem_shape))


@dataclass(frozen=True)
class CursorShape:
    row_shape: DictShape
    row_may_be_missing: bool

    def join(self, other: CursorShape) -> CursorShape:
        return CursorShape(
            self.row_shape.join(other.row_shape),
            self.row_may_be_missing or other.row_may_be_missing,
        )


@dataclass(frozen=True)
class ColOrigin:
    source: str
    column: str
    sql_type: str


@dataclass(frozen=True)
class Fact:
    kind: str  # "BOTTOM" | "TOP" | "VALUE"
    null: Nullability = Nullability.MAYBE_NONE
    dict_shape: Optional[DictShape] = None
    row_list_shape: Optional[RowListShape] = None
    cursor_shape: Optional[CursorShape] = None
    dict_val_shape: Optional[DictShape] = None
    pair_val_shape: Optional[DictShape] = None
    truthy: Optional[bool] = None
    is_empty_list: bool = False
    inst_cids: FrozenSet[str] = frozenset()
    col_origin: Optional[ColOrigin] = None
    tuple_items: Optional[Tuple[Fact, ...]] = None

    def is_bottom(self) -> bool:
        return self.kind == "BOTTOM"

    def is_top(self) -> bool:
        return self.kind == "TOP"

    def is_non_none(self) -> bool:
        return self.kind == "VALUE" and self.null == Nullability.NON_NONE

    def is_none_only(self) -> bool:
        return self.kind == "VALUE" and self.null == Nullability.NONE_ONLY


BOTTOM = Fact("BOTTOM")
TOP = Fact("TOP")
NONE_FACT = Fact("VALUE", null=Nullability.NONE_ONLY, truthy=False)
NON_NONE_FACT = Fact("VALUE", null=Nullability.NON_NONE)
NON_NONE_TRUTHY = Fact("VALUE", null=Nullability.NON_NONE, truthy=True)
NON_NONE_FALSY = Fact("VALUE", null=Nullability.NON_NONE, truthy=False)
EMPTY_LIST_FACT = Fact("VALUE", null=Nullability.NON_NONE, truthy=False, is_empty_list=True)
MAYBE_NONE_FACT = Fact("VALUE", null=Nullability.MAYBE_NONE)


def _strip_tuple(f: Fact) -> Fact:
    if f.tuple_items is None:
        return f
    return Fact(
        kind=f.kind, null=f.null, dict_shape=f.dict_shape, row_list_shape=f.row_list_shape,
        cursor_shape=f.cursor_shape, dict_val_shape=f.dict_val_shape, pair_val_shape=f.pair_val_shape,
        truthy=f.truthy, is_empty_list=f.is_empty_list, inst_cids=f.inst_cids,
        col_origin=f.col_origin, tuple_items=None,
    )


def join_fact(a: Fact, b: Fact) -> Fact:
    if a is b or a == b:
        return a
    if a.kind == "BOTTOM":
        return b
    if b.kind == "BOTTOM":
        return a
    if a.kind == "TOP" or b.kind == "TOP":
        return TOP

    null = join_null(a.null, b.null)
    truthy = a.truthy if a.truthy == b.truthy else None
    is_empty_list = a.is_empty_list and b.is_empty_list

    if a.null == Nullability.NONE_ONLY:
        ds = b.dict_shape
    elif b.null == Nullability.NONE_ONLY:
        ds = a.dict_shape
    elif a.dict_shape is not None and b.dict_shape is not None:
        ds = a.dict_shape.join(b.dict_shape)
    else:
        ds = None

    if a.null == Nullability.NONE_ONLY or a.is_empty_list:
        rls = b.row_list_shape
    elif b.null == Nullability.NONE_ONLY or b.is_empty_list:
        rls = a.row_list_shape
    elif a.row_list_shape is not None and b.row_list_shape is not None:
        rls = a.row_list_shape.join(b.row_list_shape)
    else:
        rls = None

    if a.null == Nullability.NONE_ONLY:
        cs = b.cursor_shape
    elif b.null == Nullability.NONE_ONLY:
        cs = a.cursor_shape
    elif a.cursor_shape is not None and b.cursor_shape is not None:
        cs = a.cursor_shape.join(b.cursor_shape)
    else:
        cs = None

    a_empty_dict = (a.dict_shape is not None and not a.dict_shape.must_keys and a.dict_shape.may_keys == frozenset())
    b_empty_dict = (b.dict_shape is not None and not b.dict_shape.must_keys and b.dict_shape.may_keys == frozenset())
    if a.null == Nullability.NONE_ONLY or a_empty_dict:
        dvs = b.dict_val_shape
    elif b.null == Nullability.NONE_ONLY or b_empty_dict:
        dvs = a.dict_val_shape
    elif a.dict_val_shape is not None and b.dict_val_shape is not None:
        dvs = a.dict_val_shape.join(b.dict_val_shape)
    else:
        dvs = None

    if a.null == Nullability.NONE_ONLY:
        pvs = b.pair_val_shape
    elif b.null == Nullability.NONE_ONLY:
        pvs = a.pair_val_shape
    elif a.pair_val_shape is not None and b.pair_val_shape is not None:
        pvs = a.pair_val_shape.join(b.pair_val_shape)
    else:
        pvs = None

    if a.null == Nullability.NONE_ONLY:
        cids = b.inst_cids
    elif b.null == Nullability.NONE_ONLY:
        cids = a.inst_cids
    elif a.inst_cids and b.inst_cids:
        merged = a.inst_cids | b.inst_cids
        cids = merged if len(merged) <= 8 else frozenset()
    else:
        cids = frozenset()

    if null == Nullability.NON_NONE and a.col_origin is not None and b.col_origin is not None:
        co: Optional[ColOrigin] = a.col_origin
    else:
        co = None

    if a.null == Nullability.NONE_ONLY:
        ti = b.tuple_items
    elif b.null == Nullability.NONE_ONLY:
        ti = a.tuple_items
    elif a.tuple_items is not None and b.tuple_items is not None and len(a.tuple_items) == len(b.tuple_items):
        ti = tuple(_strip_tuple(join_fact(x, y)) for x, y in zip(a.tuple_items, b.tuple_items))
    else:
        ti = None

    return Fact(
        kind="VALUE", null=null, dict_shape=ds, row_list_shape=rls, cursor_shape=cs,
        dict_val_shape=dvs, pair_val_shape=pvs, truthy=truthy, is_empty_list=is_empty_list,
        inst_cids=cids, col_origin=co, tuple_items=ti,
    )


def narrow_non_none(f: Fact) -> Fact:
    if f.kind == "BOTTOM":
        return BOTTOM
    if f.kind == "TOP":
        return NON_NONE_FACT
    if f.null == Nullability.NON_NONE:
        return f
    return Fact(
        kind="VALUE", null=Nullability.NON_NONE, dict_shape=f.dict_shape,
        row_list_shape=f.row_list_shape, cursor_shape=f.cursor_shape,
        dict_val_shape=f.dict_val_shape, pair_val_shape=f.pair_val_shape,
        truthy=f.truthy if f.null != Nullability.NONE_ONLY else None,
        is_empty_list=f.is_empty_list, inst_cids=f.inst_cids,
        col_origin=f.col_origin, tuple_items=f.tuple_items,
    )


def narrow_none(f: Fact) -> Fact:
    if f.kind == "BOTTOM":
        return BOTTOM
    return NONE_FACT


# ---------------------------------------------------------------------------
# 2. Unified Context Builder (Single Program + Solver + ReferenceIndex + v5_sql_schema)
# ---------------------------------------------------------------------------

@dataclass
class AnalysisContext:
    program: Program
    index: ReferenceIndex
    prod_values: Dict[Tuple[Hashable, ...], Values]
    all_values: Dict[Tuple[Hashable, ...], Values]
    lines_by_rel: Dict[str, List[str]]
    changed: Set[str]
    sql_schema: Dict[str, Any]
    table_col_types: Dict[Tuple[str, str], str]
    sql_site_shapes: Dict[str, Dict[str, Any]]
    repo_method_shapes: Dict[str, Dict[str, Any]]


def build_context() -> AnalysisContext:
    return build_program_context(
        REPO_ROOT,
        iter_role_files(REPO_ROOT, ROLES, (".py",)),
        sql_schema=common.load_json("v5_sql_schema.json"),
        changed=load_v4_changed_set(),
        solve_tests=True,
    )


def build_program_context(
    root: str,
    rels: Sequence[str],
    *,
    sql_schema: Dict[str, Any],
    changed: Set[str],
    solve_tests: bool,
) -> AnalysisContext:
    """Single context builder shared by the full-repo M2 run and the M5 isolated bundles (historical / synthetic
    controls): same Program + Solver + ReferenceIndex, same `v5_sql_schema.json` shape (`tables`, `sql_site_shapes`,
    `repo_method_shapes`)."""
    t0 = time.time()
    roles = CodeRoles(role_of, TEST)
    print(f"[v5_static] building Program & Solver across {len(rels)} files...")
    program = Program(root, {}, list(rels))
    solver = Solver(program)
    solver.solve(Walker, lambda u: roles.of(u.rel) != roles.test, roles.of)
    prod_refs, prod_unres = solver.evidence()
    prod_values = dict(solver.values)
    t1 = time.time()
    print(f"[v5_static] prod solve done in {t1 - t0:.1f}s ({len(prod_refs)} refs, {len(prod_unres)} unres)")
    complete_refs: Sequence[Reference] = ()
    complete_unres: Sequence[AttributeSite] = ()
    all_values = prod_values
    if solve_tests:
        solver.solve(Walker, lambda u: roles.of(u.rel) == roles.test, lambda rel: roles.test)
        complete_refs, complete_unres = solver.evidence()
        all_values = solver.values
        t2 = time.time()
        print(f"[v5_static] test solve done in {t2 - t1:.1f}s (total {t2 - t0:.1f}s)")

    found: List[Reference] = [*prod_refs, *_callback_references(program, roles), *complete_refs]
    grouped: Dict[str, Dict[Tuple, Reference]] = defaultdict(dict)
    for reference in found:
        grouped[reference.target].setdefault(_order(reference), reference)
    unresolved: Dict[str, Dict[Tuple, AttributeSite]] = defaultdict(dict)
    for site in [*prod_unres, *complete_unres]:
        unresolved[site.name].setdefault((site.source_rel, site.line, site.col, site.source_qual), site)
    index = ReferenceIndex(
        references={target: tuple(rows[key] for key in sorted(rows)) for target, rows in grouped.items()},
        unresolved_attributes={name: tuple(sites[key] for key in sorted(sites)) for name, sites in unresolved.items()},
        functions={qual: _definition(fn) for qual, fn in program.by_qual.items()},
        module_scopes={rel: mod.scope for rel, mod in program.modules.items()},
    )

    lines_by_rel: Dict[str, List[str]] = {}
    for rel, mod in program.modules.items():
        if role_of(rel) == PRODUCTION:
            with open(os.path.join(root, rel), encoding="utf-8") as fh:
                lines_by_rel[rel] = fh.read().splitlines()
        for node in ast.walk(mod.tree):
            for child in ast.iter_child_nodes(node):
                child._parent = node  # type: ignore[attr-defined]

    table_col_types: Dict[Tuple[str, str], str] = {}
    for tname, tinfo in sql_schema.get("tables", {}).items():
        for cname, cinfo in tinfo.get("columns", {}).items():
            table_col_types[(tname, cname)] = str(cinfo.get("type") or "").upper()

    return AnalysisContext(
        program=program,
        index=index,
        prod_values=prod_values,
        all_values=all_values,
        lines_by_rel=lines_by_rel,
        changed=changed,
        sql_schema=sql_schema,
        table_col_types=table_col_types,
        sql_site_shapes=sql_schema.get("sql_site_shapes", {}),
        repo_method_shapes=sql_schema.get("repo_method_shapes", {}),
    )


# ---------------------------------------------------------------------------
# 3. Override Families & Unresolved Receiver Compatibility
# ---------------------------------------------------------------------------

def build_override_families(program: Program) -> Dict[str, FrozenSet[str]]:
    by_name: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    for qual, fn in program.by_qual.items():
        if role_of(fn.rel) == PRODUCTION and fn.owner is not None:
            by_name[fn.name].append((qual, fn.owner.cid))

    families: Dict[str, FrozenSet[str]] = {}
    for _name, members in by_name.items():
        if len(members) == 1:
            families[members[0][0]] = frozenset({members[0][0]})
            continue
        parent: Dict[str, str] = {q: q for q, _ in members}

        def find(x: str, pmap: Dict[str, str] = parent) -> str:
            while pmap[x] != x:
                pmap[x] = pmap[pmap[x]]
                x = pmap[x]
            return x

        def union(a: str, b: str, pmap: Dict[str, str] = parent) -> None:
            ra, rb = find(a, pmap), find(b, pmap)
            if ra != rb:
                pmap[ra] = rb

        for i in range(len(members)):
            q1, c1 = members[i]
            mro1 = set(program.classes[c1].mro)
            for j in range(i + 1, len(members)):
                q2, c2 = members[j]
                if c2 in mro1 or c1 in program.classes[c2].mro:
                    union(q1, q2)

        groups: Dict[str, Set[str]] = defaultdict(set)
        for q, _ in members:
            groups[find(q)].add(q)
        for grp in groups.values():
            fgrp = frozenset(grp)
            for q in grp:
                families[q] = fgrp
    return families


def _index_attr_nodes(program: Program) -> Dict[Tuple[str, int, int], ast.AST]:
    out: Dict[Tuple[str, int, int], ast.AST] = {}
    for rel, mod in program.modules.items():
        if role_of(rel) == TEST:
            continue
        for node in ast.walk(mod.tree):
            if isinstance(node, ast.Attribute):
                out[(rel, node.lineno, node.col_offset)] = node
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
                out.setdefault((rel, node.lineno, node.col_offset), node)
    return out


_NON_REPO_RECEIVER_NAMES = frozenset({
    "request", "g", "os", "sys", "re", "json", "time", "datetime", "math",
    "logging", "logger", "conn", "cursor", "cur", "db", "sqlite3", "app", "bp",
    "parser", "subparsers", "environ", "path", "Path", "flask", "werkzeug",
})

_BUILTIN_CONTAINER_OR_STR_METHODS = frozenset({
    "get", "items", "keys", "values", "update", "pop", "setdefault", "clear", "copy",
    "append", "extend", "insert", "remove", "sort", "reverse", "count", "index",
    "add", "discard", "union", "intersection", "difference",
    "strip", "lstrip", "rstrip", "split", "rsplit", "splitlines", "join", "replace",
    "startswith", "endswith", "lower", "upper", "title", "format", "encode", "decode",
    "isdigit", "isalpha", "isalnum", "isspace", "find", "rfind", "zfill",
})


def _call_shape_compatible(call: ast.Call, sig: Signature, *, bound: bool) -> bool:
    if any(isinstance(a, ast.Starred) for a in call.args):
        return True
    if any(kw.arg is None for kw in call.keywords):
        return True
    b = bind(sig, call.args, call.keywords, bound=bound)
    return b.decidable


def _receiver_values_in_solver(ctx: AnalysisContext, site: AttributeSite, recv: ast.AST) -> Optional[Values]:
    mod = ctx.program.modules.get(site.source_rel)
    if mod is None:
        return None
    if isinstance(recv, ast.Name):
        if site.source_qual != "<module>":
            pvals = ctx.prod_values.get(param_key(site.source_qual, recv.id))
            lvals = ctx.prod_values.get(local_key(site.source_qual, recv.id))
            if pvals or lvals:
                return (pvals or EMPTY) | (lvals or EMPTY)
        gvals = ctx.prod_values.get(global_key(site.source_rel, recv.id))
        if gvals:
            return gvals
        syms = ctx.program.index.module_symbols(mod.name, recv.id)
        if syms:
            return ctx.program.symbol_values(syms)
    elif isinstance(recv, ast.Attribute) and isinstance(recv.value, ast.Name):
        if site.source_qual != "<module>" and recv.value.id == "self":
            fn = ctx.program.by_qual.get(site.source_qual)
            if fn and fn.owner:
                vals = EMPTY
                for owner in fn.owner.mro:
                    fv = ctx.prod_values.get(field_key(owner, recv.attr))
                    if fv:
                        vals = vals | fv
                if vals:
                    return vals
    return None


def _is_non_repo_value_set(vals: Values) -> bool:
    if not vals:
        return False
    for v in vals:
        if isinstance(v, (Inst, ClassObj)):
            return False
    return True


def _is_definitely_builtin_expr(node: ast.AST) -> bool:
    if isinstance(node, (ast.Constant, ast.Dict, ast.List, ast.Set, ast.Tuple,
                         ast.DictComp, ast.ListComp, ast.SetComp, ast.JoinedStr,
                         ast.BinOp, ast.UnaryOp, ast.Compare)):
        return True
    if isinstance(node, ast.Call):
        ch = _attr_chain(node.func)
        tail = ch.split(".")[-1] if ch else ""
        if tail in ("str", "int", "float", "bool", "dict", "list", "set", "tuple", "frozenset",
                    "sorted", "reversed", "range", "bytes", "Counter", "defaultdict", "Path"):
            return True
    if isinstance(node, ast.Name) and node.id in _NON_REPO_RECEIVER_NAMES:
        return True
    if isinstance(node, ast.Attribute):
        ch = _attr_chain(node)
        if ch.startswith(("request.", "g.", "os.", "sys.", "re.", "json.", "datetime.", "time.", "self.logger")):
            return True
    return False


def _unresolved_site_compatible_with(
    ctx: AnalysisContext,
    site: AttributeSite,
    fn: FunctionInfo,
    attr_nodes: Dict[Tuple[str, int, int], ast.AST],
) -> bool:
    if fn.owner is None:
        node = attr_nodes.get((site.source_rel, site.line, site.col))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
            return True
        return False

    node = attr_nodes.get((site.source_rel, site.line, site.col))
    if node is None:
        return True

    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
        if node.args and _is_definitely_builtin_expr(node.args[0]):
            return False
        if node.args:
            rvals = _receiver_values_in_solver(ctx, site, node.args[0])
            if rvals is not None and _is_non_repo_value_set(rvals):
                return False
        return True

    if not isinstance(node, ast.Attribute):
        return True

    recv = node.value
    parent = getattr(node, "_parent", None)

    if _is_definitely_builtin_expr(recv):
        return False

    rvals = _receiver_values_in_solver(ctx, site, recv)
    if rvals is not None:
        if _is_non_repo_value_set(rvals):
            ext_anc = ctx.program.external_ancestry(fn.owner.cid)
            if not (ext_anc & {"builtins.dict", "builtins.list", "builtins.set", "builtins.str"}):
                return False
        inst_cids = {v.cls for v in rvals if isinstance(v, Inst)}
        if inst_cids and all(isinstance(v, (Inst, ExternalInst, Site, MapT, SeqT, Tup, ManySites)) for v in rvals):
            owner_cid = fn.owner.cid
            if not any(owner_cid in ctx.program.classes[c].mro for c in inst_cids if c in ctx.program.classes):
                return False

    if isinstance(parent, ast.Call) and parent.func is node:
        if fn.signature is not None:
            bound = fn.kind not in (STATIC,)
            if not _call_shape_compatible(parent, fn.signature, bound=bound):
                return False
        if site.name in _BUILTIN_CONTAINER_OR_STR_METHODS:
            if isinstance(recv, ast.Subscript):
                return False
            if isinstance(recv, ast.Name) and site.source_qual != "<module>":
                caller_fn = ctx.program.by_qual.get(site.source_qual)
                if caller_fn is not None and isinstance(caller_fn.node, FUNCTION_NODES):
                    for a in [*caller_fn.args.posonlyargs, *caller_fn.args.args, *caller_fn.args.kwonlyargs]:
                        if a.arg == recv.id and a.annotation is not None:
                            ann = ast.dump(a.annotation)
                            if any(tok in ann for tok in ("'dict'", "'Dict'", "'Mapping'", "'str'", "'list'", "'List'", "'set'", "'Set'", "'Sequence'")):
                                if "'Any'" not in ann:
                                    return False
    else:
        if isinstance(parent, (ast.Compare, ast.BoolOp, ast.UnaryOp, ast.BinOp, ast.Subscript, ast.FormattedValue)):
            return False
        if isinstance(parent, ast.Attribute) and parent.value is node:
            return False

    return True


# ---------------------------------------------------------------------------
# 4. SQL Shape Builders (Consuming v5_sql_schema.json)
# ---------------------------------------------------------------------------

def _sql_dict_shape_from_info(
    info: Dict[str, Any],
    table_col_types: Dict[Tuple[str, str], str],
) -> DictShape:
    must = frozenset(info.get("must_keys") or ())
    may_raw = info.get("may_keys")
    may = frozenset(may_raw) if may_raw is not None else None
    nonnull = frozenset(info.get("nonnull_keys") or ()) & must
    tables = info.get("tables") or []
    src = f"SQL:{','.join(tables)}" if tables else f"SQL:{info.get('symbol', 'query')}"
    lineage = info.get("column_lineage")
    if not lineage and info.get("sites"):
        lineage = info["sites"][0].get("column_lineage")
    col_types: List[Tuple[str, str]] = []
    if isinstance(lineage, dict):
        for k in must:
            cinfo = lineage.get(k)
            if isinstance(cinfo, dict):
                st = cinfo.get("source_table")
                sc = cinfo.get("source_col")
                if st and sc and (st, sc) in table_col_types:
                    col_types.append((k, table_col_types[(st, sc)]))
    return DictShape(
        must_keys=must,
        may_keys=may,
        nonnull_keys=nonnull,
        provenance=frozenset({"SqlRow"}),
        sources=frozenset({src}),
        col_types=tuple(sorted(col_types)),
    )


def _sql_table_dict_shape(table_name: str, sql_schema: Dict[str, Any]) -> Optional[DictShape]:
    tinfo = sql_schema.get("tables", {}).get(table_name)
    if not isinstance(tinfo, dict):
        return None
    cols = tinfo.get("columns", {})
    if not cols:
        return None
    must = frozenset(cols.keys())
    nonnull = frozenset(cname for cname, cinfo in cols.items() if cinfo.get("notnull"))
    col_types = tuple(sorted((cname, str(cinfo.get("type") or "").upper()) for cname, cinfo in cols.items()))
    return DictShape(
        must_keys=must,
        may_keys=must,
        nonnull_keys=nonnull,
        provenance=frozenset({"SqlRow"}),
        sources=frozenset({f"SQL:{table_name}"}),
        col_types=col_types,
    )


TABLE_ROW_READERS: Dict[str, int] = {
    "data/repositories/workbench_dashboard_source_repo.py::DashboardSourceRepository.table": 0,
    "data/repositories/workbench_dashboard_source_repo.py::DashboardSourceRepository.point_rows": 0,
    "data/repositories/workbench_dashboard_source_repo.py::DashboardSourceRepository.child_rows": 0,
    "data/repositories/workbench_dashboard_source_repo.py::DashboardSourceRepository.rows_in": 0,
    "core/services/workbench/facts/production_capture.py::ProductionFactsCapture.table": 0,
    "core/services/workbench/facts/production_capture.py::ProductionFactsCapture.business_table": 0,
    "core/services/workbench/facts/production_capture.py::table_rows": 1,
    "core/services/workbench/facts/candidate_facts.py::GenerationFacts.table": 0,
    "core/services/workbench/history_entries/conditions_source.py::ConditionSource.table": 0,
}

NON_NONE_BUILTINS = frozenset({
    "str", "int", "float", "bool", "dict", "list", "set", "tuple", "frozenset",
    "bytes", "bytearray", "range", "sorted", "reversed", "enumerate", "zip", "len",
    "sum", "min", "max", "any", "all", "abs", "round", "repr", "format", "object",
    "Counter", "defaultdict", "OrderedDict", "Path", "Decimal", "Fraction",
    "type", "id", "hash", "ord", "chr", "hex", "oct", "bin", "isinstance", "issubclass",
    "hasattr", "callable", "vars", "dir", "map", "filter", "super", "slice", "property",
    "staticmethod", "classmethod",
})

NON_NONE_STDLIB_CALLS = frozenset({
    "datetime.now", "datetime.utcnow", "datetime.fromisoformat", "datetime.strptime",
    "date.today", "date.fromisoformat", "time.monotonic", "time.time", "time.perf_counter",
    "uuid.uuid4", "json.dumps", "os.path.join", "os.path.abspath", "os.path.dirname",
    "os.path.basename", "os.path.exists", "os.path.isfile", "os.path.isdir",
    "os.path.normpath", "os.path.relpath", "os.getcwd", "re.compile", "re.escape",
    "re.sub", "re.findall", "re.split", "math.floor", "math.ceil", "math.sqrt",
    "itertools.chain", "functools.partial", "hashlib.sha256", "hashlib.md5",
})

NON_NONE_METHODS = frozenset({
    "strip", "lstrip", "rstrip", "lower", "upper", "title", "replace", "split",
    "rsplit", "splitlines", "join", "format", "startswith", "endswith", "encode",
    "decode", "zfill", "ljust", "rjust", "count", "find", "rfind", "index",
    "isdigit", "isalpha", "isalnum", "isspace",
    "isoformat", "strftime", "timestamp", "weekday", "isoweekday",
    "keys", "values", "items", "copy", "union", "intersection", "difference",
})

NONE_RETURNING_METHODS = frozenset({
    "append", "extend", "insert", "remove", "clear", "reverse", "sort",
    "update", "add", "discard",
})

EXTERNAL_DICT_ATTRS = frozenset({
    "request.args", "request.form", "request.values", "request.headers",
    "request.json", "request.cookies", "os.environ",
})

Key = Tuple[str, str, str]


# ---------------------------------------------------------------------------
# 5. V5 Fixed MustDataflowEngine
# ---------------------------------------------------------------------------

class MustDataflowEngine:
    def __init__(self, ctx: AnalysisContext) -> None:
        self.ctx = ctx
        self.program = ctx.program
        self.index = ctx.index
        self.override_families = build_override_families(self.program)
        self.attr_nodes = _index_attr_nodes(self.program)

        self.prod_calls_by_span: Dict[Tuple[str, Tuple[int, int, int, int]], List[Reference]] = defaultdict(list)
        self.prod_refs_by_target: Dict[str, List[Reference]] = defaultdict(list)
        self.test_refs_by_target: Dict[str, List[Reference]] = defaultdict(list)
        for target_qual, refs in self.index.references.items():
            for ref in refs:
                if ref.origin == TEST:
                    self.test_refs_by_target[target_qual].append(ref)
                else:
                    self.prod_refs_by_target[target_qual].append(ref)
                    if ref.kind in (CALL, CONSTRUCTOR):
                        self.prod_calls_by_span[(ref.source_rel, ref.span)].append(ref)

        self.units: List[Union[ModuleInfo, FunctionInfo]] = []
        self.unit_id_by_qual: Dict[str, int] = {}
        for rel, mod in self.program.modules.items():
            if role_of(rel) != TEST:
                self.units.append(mod)
        for fn in self.program.functions.values():
            if role_of(fn.rel) != TEST and fn.kind != LAMBDA:
                self.unit_id_by_qual[fn.qual] = len(self.units)
                self.units.append(fn)

        self.facts: Dict[Key, Fact] = {}
        self.readers: Dict[Key, Set[int]] = defaultdict(set)
        self.pending: Dict[Key, Fact] = {}
        self.queue: List[int] = []
        self.queued: Set[int] = set()
        self.walks: Dict[int, int] = defaultdict(int)
        self.current_unit: int = -1

        self.func_open_reason: Dict[str, str] = {}
        self.param_complete: Dict[Tuple[str, str], bool] = {}
        self.param_prod_call_count: Dict[Tuple[str, str], int] = defaultdict(int)
        self.param_prod_omitted_count: Dict[Tuple[str, str], int] = defaultdict(int)
        self.authoritative_sql_returns: Set[str] = set()
        self.closed_init_count: int = 0

        self.extract_mode: bool = False
        self.hits: List[Dict[str, Any]] = []
        self._seen_hit_keys: Set[Tuple[Any, ...]] = set()

        self._classify_completeness()
        self._seed_initial_facts()

    def _classify_completeness(self) -> None:
        prod_unres_by_name: Dict[str, List[AttributeSite]] = defaultdict(list)
        for name, sites in self.index.unresolved_attributes.items():
            for s in sites:
                if s.origin != TEST:
                    prod_unres_by_name[name].append(s)

        for qual, fn in self.program.by_qual.items():
            if role_of(fn.rel) != PRODUCTION or fn.kind == LAMBDA:
                continue
            sig = fn.signature
            if sig is None:
                self.func_open_reason[qual] = "no_signature"
                continue

            # V5 FIX: Do NOT exclude explicit `__init__` as open "dunder"!
            # Close explicit `__init__` methods that have complete constructor call-sites.
            if fn.name.startswith("__") and fn.name.endswith("__") and fn.name != "__init__":
                self.func_open_reason[qual] = "dunder"
                continue
            if fn.name == "__init__":
                if fn.owner is None:
                    self.func_open_reason[qual] = "dunder"
                    continue
                ext_anc = self.program.external_ancestry(fn.owner.cid)
                if ext_anc & {"builtins.BaseException", "builtins.Exception", "flask.views.View", "flask.views.MethodView"}:
                    self.func_open_reason[qual] = "external_subclass_init"
                    continue
            if fn.rel == "app.py" and fn.name in ("main", "create_app"):
                self.func_open_reason[qual] = "app_entry"
                continue
            if not sig.exact:
                self.func_open_reason[qual] = "non_transparent_decorator"
                continue

            refs = self.prod_refs_by_target.get(qual, [])
            non_call_kinds = {r.kind for r in refs if r.kind not in (CALL, CONSTRUCTOR, PROPERTY)}
            if non_call_kinds:
                self.func_open_reason[qual] = f"escaped_or_hook:{','.join(sorted(non_call_kinds))}"
                continue

            call_refs = [r for r in refs if r.kind in (CALL, CONSTRUCTOR)]
            if not call_refs:
                self.func_open_reason[qual] = "zero_prod_calls"
                continue

            if all(r.source_qual == qual for r in call_refs):
                self.func_open_reason[qual] = "self_recursive_only"
                continue

            unres_sites = prod_unres_by_name.get(fn.name, ())
            compat_site: Optional[AttributeSite] = None
            for site in unres_sites:
                if _unresolved_site_compatible_with(self.ctx, site, fn, self.attr_nodes):
                    compat_site = site
                    break
            if compat_site is not None:
                self.func_open_reason[qual] = f"unresolved_compat:{compat_site.source_rel}:{compat_site.line}"
                continue

            if fn.name == "__init__":
                self.closed_init_count += 1

            all_params = list(sig.positional) + list(sig.kwonly)
            if fn.owner is not None and fn.kind != STATIC and all_params:
                all_params = all_params[1:]

            for pname in all_params:
                complete = True
                call_cnt = 0
                omitted_cnt = 0
                for ref in call_refs:
                    b = ref.binding
                    if b is None:
                        complete = False
                        break
                    arg_names = [n for n, _ in b.arguments]
                    if b.decidable:
                        call_cnt += 1
                        if pname in b.defaulted:
                            omitted_cnt += 1
                    else:
                        if arg_names.count(pname) == 1 and pname not in b.defaulted:
                            expr_for_p = next(e for n, e in b.arguments if n == pname)
                            if not isinstance(expr_for_p, ast.Starred):
                                call_cnt += 1
                                continue
                        complete = False
                        break
                self.param_complete[(qual, pname)] = complete and call_cnt > 0
                self.param_prod_call_count[(qual, pname)] = call_cnt
                self.param_prod_omitted_count[(qual, pname)] = omitted_cnt

    def _seed_initial_facts(self) -> None:
        # V5 FIX: Only seed STRICT direct returners from v5_sql_schema.json["repo_method_shapes"] (86 methods).
        # Methods that transform rows into tuples/lists (like side_batch_labels) are NOT in repo_method_shapes;
        # instead their SQL callsites get column shapes via sql_site_shapes and Python dataflow determines return shape!
        for qual, sinfo in self.ctx.repo_method_shapes.items():
            rk = sinfo.get("return_kind")
            if rk == "direct_row":
                ds = _sql_dict_shape_from_info(sinfo, self.ctx.table_col_types)
                null = Nullability.MAYBE_NONE if sinfo.get("row_may_be_missing", True) else Nullability.NON_NONE
                self.facts[("return", qual, "")] = Fact("VALUE", null=null, dict_shape=ds)
                self.authoritative_sql_returns.add(qual)
            elif rk == "direct_rows":
                ds = _sql_dict_shape_from_info(sinfo, self.ctx.table_col_types)
                self.facts[("return", qual, "")] = Fact("VALUE", null=Nullability.NON_NONE, row_list_shape=RowListShape(ds))
                self.authoritative_sql_returns.add(qual)
            elif rk == "direct_value":
                nn = sinfo.get("nonnull_keys") or []
                may_miss = bool(sinfo.get("row_may_be_missing", True))
                if nn and not may_miss:
                    tables = sinfo.get("tables") or []
                    src = f"SQL:{','.join(tables)}" if tables else f"SQL:{sinfo.get('symbol', '')}"
                    col = nn[0]
                    st = self.ctx.table_col_types.get((tables[0], col), "") if tables else ""
                    self.facts[("return", qual, "")] = Fact(
                        "VALUE", null=Nullability.NON_NONE, col_origin=ColOrigin(src, col, st)
                    )
                else:
                    self.facts[("return", qual, "")] = MAYBE_NONE_FACT
                self.authoritative_sql_returns.add(qual)

        for qual, fn in self.program.by_qual.items():
            if role_of(fn.rel) == TEST or fn.kind == LAMBDA:
                continue
            sig = fn.signature
            if sig is None:
                continue
            all_params = list(sig.positional) + list(sig.kwonly)
            start_idx = 0
            if fn.owner is not None and fn.kind != STATIC and all_params:
                self.facts[("param", qual, all_params[0])] = Fact(
                    "VALUE", null=Nullability.NON_NONE, inst_cids=frozenset({fn.owner.cid})
                )
                start_idx = 1

            is_open = qual in self.func_open_reason or role_of(fn.rel) != PRODUCTION
            for pname in all_params[start_idx:]:
                if is_open or not self.param_complete.get((qual, pname), False):
                    pvals = self.ctx.prod_values.get(param_key(qual, pname), EMPTY)
                    cids = frozenset(v.cls for v in pvals if isinstance(v, Inst))
                    if cids and len(cids) <= 4 and all(isinstance(v, Inst) for v in pvals):
                        self.facts[("param", qual, pname)] = Fact(
                            "VALUE", null=Nullability.MAYBE_NONE, inst_cids=cids
                        )
                    else:
                        self.facts[("param", qual, pname)] = TOP

            if sig.vararg:
                self.facts[("param", qual, sig.vararg)] = NON_NONE_FACT
            if sig.kwarg:
                self.facts[("param", qual, sig.kwarg)] = NON_NONE_FACT

    def _read(self, key: Key) -> Fact:
        if self.current_unit >= 0 and not self.extract_mode:
            self.readers[key].add(self.current_unit)
        return self.facts.get(key, BOTTOM)

    def _write(self, key: Key, val: Fact) -> None:
        if self.extract_mode or val.is_bottom():
            return
        if key[0] == "return" and key[1] in self.authoritative_sql_returns:
            return
        old_p = self.pending.get(key)
        self.pending[key] = val if old_p is None else join_fact(old_p, val)

    def _enqueue(self, unit_id: int) -> None:
        if unit_id not in self.queued:
            self.queued.add(unit_id)
            heappush(self.queue, unit_id)

    def _flush(self) -> None:
        for key, val in self.pending.items():
            old = self.facts.get(key, BOTTOM)
            new = join_fact(old, val)
            if new != old:
                self.facts[key] = new
                for uid in self.readers.get(key, ()):
                    self._enqueue(uid)
        self.pending = {}

    def solve(self) -> None:
        t0 = time.time()
        for uid, unit in enumerate(self.units):
            if isinstance(unit, FunctionInfo) and unit.signature is not None:
                for pname in (*unit.signature.positional, *unit.signature.kwonly):
                    self.readers[("param", unit.qual, pname)].add(uid)

        for uid in range(len(self.units)):
            self._enqueue(uid)

        total_walks = 0
        while self.queue:
            uid = heappop(self.queue)
            self.queued.discard(uid)
            self.walks[uid] += 1
            total_walks += 1
            self.current_unit = uid
            unit = self.units[uid]
            if self.walks[uid] > 30:
                if isinstance(unit, FunctionInfo):
                    self._write(("return", unit.qual, ""), TOP)
                self._flush()
                continue
            self._eval_unit(unit)
            self._flush()

        closed_bottoms = 0
        for key, reader_uids in list(self.readers.items()):
            if self.facts.get(key, BOTTOM).is_bottom():
                self.facts[key] = TOP
                closed_bottoms += 1
                for ruid in reader_uids:
                    self._enqueue(ruid)

        stage2_walks = 0
        while self.queue:
            uid = heappop(self.queue)
            self.queued.discard(uid)
            self.walks[uid] += 1
            stage2_walks += 1
            self.current_unit = uid
            unit = self.units[uid]
            if self.walks[uid] > 45:
                if isinstance(unit, FunctionInfo):
                    self._write(("return", unit.qual, ""), TOP)
                self._flush()
                continue
            self._eval_unit(unit)
            self._flush()

        print(
            f"[v5_must] fixed point converged in {time.time() - t0:.2f}s "
            f"(stage1={total_walks}, closed_bottoms={closed_bottoms}, stage2={stage2_walks}, "
            f"closed_inits={self.closed_init_count})"
        )

        self.extract_mode = True
        self.current_unit = -1
        for unit in self.units:
            if isinstance(unit, FunctionInfo) and role_of(unit.rel) == PRODUCTION:
                self._eval_unit(unit)

    def _eval_unit(self, unit: Union[ModuleInfo, FunctionInfo]) -> None:
        if isinstance(unit, ModuleInfo):
            env: Dict[str, Fact] = {}
            self._eval_block(unit.tree.body, env, unit, None, is_module=True)
            for name, f in env.items():
                self._write(("global", unit.rel, name), f)
            return

        fn = unit
        node = fn.node
        if not isinstance(node, FUNCTION_NODES):
            return
        env = {}
        sig = fn.signature
        if sig is not None:
            for pname in (*sig.positional, *sig.kwonly):
                pf = self._read(("param", fn.qual, pname))
                if pf.is_bottom():
                    pf = TOP if self.extract_mode else BOTTOM
                if pf.kind == "VALUE" and not pf.inst_cids:
                    pvals = self.ctx.prod_values.get(param_key(fn.qual, pname), EMPTY)
                    cids = frozenset(v.cls for v in pvals if isinstance(v, Inst))
                    if cids and len(cids) <= 4 and all(isinstance(v, Inst) for v in pvals):
                        pf = Fact(
                            kind=pf.kind, null=pf.null, dict_shape=pf.dict_shape,
                            row_list_shape=pf.row_list_shape, cursor_shape=pf.cursor_shape,
                            truthy=pf.truthy, is_empty_list=pf.is_empty_list,
                            inst_cids=cids, col_origin=pf.col_origin, tuple_items=pf.tuple_items,
                        )
                elif pf.kind == "TOP":
                    pvals = self.ctx.prod_values.get(param_key(fn.qual, pname), EMPTY)
                    cids = frozenset(v.cls for v in pvals if isinstance(v, Inst))
                    if cids and len(cids) <= 4 and all(isinstance(v, Inst) for v in pvals):
                        pf = Fact("VALUE", null=Nullability.MAYBE_NONE, inst_cids=cids)
                env[pname] = pf
            if sig.vararg:
                env[sig.vararg] = NON_NONE_FACT
            if sig.kwarg:
                env[sig.kwarg] = NON_NONE_FACT

        returns: List[Fact] = []
        assigned_locals: Dict[str, Fact] = dict(env)
        _out_env, falls_through = self._eval_block(
            node.body, env, fn.module, fn, is_module=False, returns=returns, assigned_locals=assigned_locals
        )

        if fn.is_generator:
            ret_fact = NON_NONE_FACT
        else:
            if falls_through:
                returns.append(NONE_FACT)
            if not returns:
                ret_fact = BOTTOM
            else:
                ret_fact = BOTTOM
                for rf in returns:
                    ret_fact = join_fact(ret_fact, rf)
        if not ret_fact.is_bottom():
            self._write(("return", fn.qual, ""), ret_fact)

        for lname, lf in assigned_locals.items():
            if not lf.is_bottom():
                self._write(("local", fn.qual, lname), lf)

    def _narrow_condition(
        self, test: ast.expr, env: Dict[str, Fact], mod: ModuleInfo, fn: Optional[FunctionInfo]
    ) -> Tuple[Dict[str, Fact], Dict[str, Fact]]:
        t_env = dict(env)
        f_env = dict(env)

        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            sub_t, sub_f = self._narrow_condition(test.operand, env, mod, fn)
            return sub_f, sub_t

        if isinstance(test, ast.BoolOp):
            if isinstance(test.op, ast.And):
                cur_t = dict(env)
                for v in test.values:
                    self._eval_expr(v, cur_t, mod, fn)
                    cur_t, _ = self._narrow_condition(v, cur_t, mod, fn)
                return cur_t, f_env
            if isinstance(test.op, ast.Or):
                cur_f = dict(env)
                for v in test.values:
                    self._eval_expr(v, cur_f, mod, fn)
                    _, cur_f = self._narrow_condition(v, cur_f, mod, fn)
                return t_env, cur_f

        self._eval_expr(test, env, mod, fn)

        if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
            op = test.ops[0]
            lhs, rhs = test.left, test.comparators[0]
            if isinstance(op, (ast.Is, ast.IsNot)):
                target_name: Optional[str] = None
                if isinstance(lhs, ast.Name) and _is_const_none(rhs):
                    target_name = lhs.id
                elif isinstance(rhs, ast.Name) and _is_const_none(lhs):
                    target_name = rhs.id
                if target_name is not None:
                    cur = env.get(target_name, TOP)
                    if isinstance(op, ast.Is):
                        t_env[target_name] = narrow_none(cur)
                        f_env[target_name] = narrow_non_none(cur)
                    else:
                        t_env[target_name] = narrow_non_none(cur)
                        f_env[target_name] = narrow_none(cur)
                    return t_env, f_env

        if isinstance(test, ast.Name):
            cur = env.get(test.id, TOP)
            t_env[test.id] = narrow_non_none(cur)
            return t_env, f_env

        if isinstance(test, ast.Call) and isinstance(test.func, ast.Name) and test.func.id == "isinstance":
            if len(test.args) == 2 and isinstance(test.args[0], ast.Name):
                cur = env.get(test.args[0].id, TOP)
                t_env[test.args[0].id] = narrow_non_none(cur)
                return t_env, f_env

        return t_env, f_env

    def _join_envs(self, a: Dict[str, Fact], b: Dict[str, Fact]) -> Dict[str, Fact]:
        keys = set(a.keys()) | set(b.keys())
        out: Dict[str, Fact] = {}
        for k in keys:
            fa = a.get(k, BOTTOM)
            fb = b.get(k, BOTTOM)
            if fa.is_bottom() and not fb.is_bottom():
                out[k] = fb
            elif fb.is_bottom() and not fa.is_bottom():
                out[k] = fa
            else:
                out[k] = join_fact(fa, fb)
        return out

    def _eval_block(
        self, stmts: Sequence[ast.stmt], env: Dict[str, Fact], mod: ModuleInfo, fn: Optional[FunctionInfo],
        *, is_module: bool = False, returns: Optional[List[Fact]] = None,
        assigned_locals: Optional[Dict[str, Fact]] = None,
    ) -> Tuple[Dict[str, Fact], bool]:
        cur = dict(env)
        for st in stmts:
            cur, falls = self._eval_stmt(
                st, cur, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals
            )
            if not falls:
                return cur, False
        return cur, True

    def _bind_target(
        self, target: ast.AST, val: Fact, env: Dict[str, Fact], mod: ModuleInfo,
        fn: Optional[FunctionInfo], is_module: bool, assigned_locals: Optional[Dict[str, Fact]],
    ) -> None:
        if isinstance(target, ast.Name):
            env[target.id] = val
            if assigned_locals is not None:
                prev = assigned_locals.get(target.id, BOTTOM)
                assigned_locals[target.id] = join_fact(prev, val)
            if is_module:
                self._write(("global", mod.rel, target.id), val)
        elif isinstance(target, (ast.Tuple, ast.List)):
            elts = target.elts
            has_star = any(isinstance(e, ast.Starred) for e in elts)
            if not has_star and val.kind == "VALUE" and val.tuple_items is not None and len(val.tuple_items) == len(elts):
                for e, item_f in zip(elts, val.tuple_items):
                    self._bind_target(e, item_f, env, mod, fn, is_module, assigned_locals)
            else:
                for e in elts:
                    if isinstance(e, ast.Starred):
                        self._bind_target(e.value, NON_NONE_FACT, env, mod, fn, is_module, assigned_locals)
                    else:
                        self._bind_target(e, TOP, env, mod, fn, is_module, assigned_locals)
        elif isinstance(target, ast.Attribute):
            recv_f = self._eval_expr(target.value, env, mod, fn)
            cids = recv_f.inst_cids
            if not cids and isinstance(target.value, ast.Name) and target.value.id == "self" and fn and fn.owner:
                cids = frozenset({fn.owner.cid})
            for cid in cids:
                self._write(("field", cid, target.attr), val)
        elif isinstance(target, ast.Subscript):
            self._eval_expr(target.value, env, mod, fn)
            sl = _subscript_slice(target)
            self._eval_expr(sl, env, mod, fn)
            if isinstance(target.value, ast.Name) and target.value.id in env:
                df = env[target.value.id]
                if df.kind == "VALUE" and df.dict_shape is not None:
                    k = _const_str(sl)
                    v_nn = val.is_non_none()
                    new_ds = df.dict_shape.with_set_key(k, v_nn) if k is not None else df.dict_shape.with_dynamic_set(v_nn)
                    new_f = Fact(
                        kind="VALUE", null=df.null, dict_shape=new_ds,
                        row_list_shape=df.row_list_shape, cursor_shape=df.cursor_shape,
                        truthy=True, inst_cids=df.inst_cids,
                    )
                    env[target.value.id] = new_f
                    if assigned_locals is not None:
                        assigned_locals[target.value.id] = join_fact(assigned_locals.get(target.value.id, BOTTOM), new_f)

    def _eval_stmt(
        self, st: ast.stmt, env: Dict[str, Fact], mod: ModuleInfo, fn: Optional[FunctionInfo],
        *, is_module: bool, returns: Optional[List[Fact]], assigned_locals: Optional[Dict[str, Fact]],
    ) -> Tuple[Dict[str, Fact], bool]:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for d in st.decorator_list:
                    self._eval_expr(d, env, mod, fn)
                for d in st.args.defaults:
                    self._eval_expr(d, env, mod, fn)
                for d in st.args.kw_defaults:
                    if d is not None:
                        self._eval_expr(d, env, mod, fn)
            self._bind_target(ast.Name(id=st.name, ctx=ast.Store()), NON_NONE_TRUTHY, env, mod, fn, is_module, assigned_locals)
            return env, True

        if isinstance(st, ast.Return):
            rf = NONE_FACT if st.value is None else self._eval_expr(st.value, env, mod, fn)
            if returns is not None:
                returns.append(rf)
            return env, False

        if isinstance(st, ast.Raise):
            if st.exc is not None:
                self._eval_expr(st.exc, env, mod, fn)
            if st.cause is not None:
                self._eval_expr(st.cause, env, mod, fn)
            return env, False

        if isinstance(st, (ast.Break, ast.Continue)):
            return env, False

        if isinstance(st, ast.Assign):
            val = self._eval_expr(st.value, env, mod, fn)
            for t in st.targets:
                self._bind_target(t, val, env, mod, fn, is_module, assigned_locals)
            return env, True

        if isinstance(st, ast.AnnAssign):
            if st.value is not None:
                val = self._eval_expr(st.value, env, mod, fn)
                self._bind_target(st.target, val, env, mod, fn, is_module, assigned_locals)
            return env, True

        if isinstance(st, ast.AugAssign):
            self._eval_expr(st.target, env, mod, fn)
            self._eval_expr(st.value, env, mod, fn)
            if isinstance(st.target, ast.Name):
                env[st.target.id] = NON_NONE_FACT
                if assigned_locals is not None:
                    assigned_locals[st.target.id] = join_fact(assigned_locals.get(st.target.id, BOTTOM), NON_NONE_FACT)
            return env, True

        if isinstance(st, ast.Delete):
            for t in st.targets:
                if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id in env:
                    df = env[t.value.id]
                    if df.kind == "VALUE" and df.dict_shape is not None:
                        k = _const_str(_subscript_slice(t))
                        new_ds = df.dict_shape.with_deleted_key(k)
                        env[t.value.id] = Fact(
                            kind="VALUE", null=df.null, dict_shape=new_ds,
                            row_list_shape=df.row_list_shape, cursor_shape=df.cursor_shape,
                            inst_cids=df.inst_cids,
                        )
                elif isinstance(t, ast.Name):
                    env.pop(t.id, None)
            return env, True

        if isinstance(st, ast.Expr):
            self._eval_expr(st.value, env, mod, fn)
            return env, True

        if isinstance(st, ast.Assert):
            t_env, _ = self._narrow_condition(st.test, env, mod, fn)
            if st.msg is not None:
                self._eval_expr(st.msg, env, mod, fn)
            return t_env, True

        if isinstance(st, ast.If):
            t_env, f_env = self._narrow_condition(st.test, env, mod, fn)
            t_out, t_fall = self._eval_block(
                st.body, t_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals
            )
            f_out, f_fall = self._eval_block(
                st.orelse, f_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals
            )
            if t_fall and f_fall:
                return self._join_envs(t_out, f_out), True
            if t_fall:
                return t_out, True
            if f_fall:
                return f_out, True
            return env, False

        if isinstance(st, (ast.For, ast.AsyncFor)):
            iter_f = self._eval_expr(st.iter, env, mod, fn)
            elem_f = self._iter_elem_fact(iter_f)
            loop_env = dict(env)
            self._bind_target(st.target, elem_f, loop_env, mod, fn, is_module, assigned_locals)
            saved_extract = self.extract_mode
            if saved_extract:
                self.extract_mode = False
                b1_env, _ = self._eval_block(st.body, loop_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
                loop_env = self._join_envs(loop_env, b1_env)
                self._bind_target(st.target, elem_f, loop_env, mod, fn, is_module, assigned_locals)
                self.extract_mode = True
                b2_env, _ = self._eval_block(st.body, loop_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
            else:
                b1_env, _ = self._eval_block(st.body, loop_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
                loop_env = self._join_envs(loop_env, b1_env)
                self._bind_target(st.target, elem_f, loop_env, mod, fn, is_module, assigned_locals)
                b2_env, _ = self._eval_block(st.body, loop_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
            after_env = self._join_envs(env, b2_env)
            if st.orelse:
                o_out, o_fall = self._eval_block(st.orelse, after_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
                return self._join_envs(after_env, o_out) if o_fall else after_env, True
            return after_env, True

        if isinstance(st, ast.While):
            t_env, f_env = self._narrow_condition(st.test, env, mod, fn)
            saved_extract = self.extract_mode
            if saved_extract:
                self.extract_mode = False
                b1_env, _ = self._eval_block(st.body, t_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
                loop_env = self._join_envs(t_env, b1_env)
                self.extract_mode = True
                b2_env, _ = self._eval_block(st.body, loop_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
            else:
                b1_env, _ = self._eval_block(st.body, t_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
                loop_env = self._join_envs(t_env, b1_env)
                b2_env, _ = self._eval_block(st.body, loop_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
            after_env = self._join_envs(f_env, b2_env)
            if st.orelse:
                o_out, _ = self._eval_block(st.orelse, after_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
                after_env = self._join_envs(after_env, o_out)
            if isinstance(st.test, ast.Constant) and st.test.value is True:
                has_break = any(isinstance(n, ast.Break) for n in ast.walk(st))
                return after_env, has_break
            return after_env, True

        if isinstance(st, (ast.With, ast.AsyncWith)):
            cur = dict(env)
            for item in st.items:
                self._eval_expr(item.context_expr, cur, mod, fn)
                if item.optional_vars is not None:
                    self._bind_target(item.optional_vars, TOP, cur, mod, fn, is_module, assigned_locals)
            return self._eval_block(st.body, cur, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)

        if isinstance(st, ast.Try):
            b_out, b_fall = self._eval_block(st.body, env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
            o_out, o_fall = (b_out, b_fall)
            if st.orelse and b_fall:
                o_out, o_fall = self._eval_block(st.orelse, b_out, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
            h_base = self._join_envs(env, b_out)
            any_fall = o_fall
            merged = o_out if o_fall else None
            for h in st.handlers:
                h_env = dict(h_base)
                if h.name:
                    h_env[h.name] = NON_NONE_FACT
                ho, hf = self._eval_block(h.body, h_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
                if hf:
                    any_fall = True
                    merged = ho if merged is None else self._join_envs(merged, ho)
            out_env = merged if merged is not None else h_base
            if st.finalbody:
                f_out, f_fall = self._eval_block(st.finalbody, out_env, mod, fn, is_module=is_module, returns=returns, assigned_locals=assigned_locals)
                return f_out, (any_fall and f_fall)
            return out_env, any_fall

        return env, True

    def _iter_elem_fact(self, iter_f: Fact) -> Fact:
        if iter_f.is_bottom():
            return TOP if self.extract_mode else BOTTOM
        if iter_f.kind != "VALUE":
            return TOP
        if iter_f.row_list_shape is not None:
            return Fact("VALUE", null=Nullability.NON_NONE, dict_shape=iter_f.row_list_shape.elem_shape)
        if iter_f.cursor_shape is not None:
            return Fact("VALUE", null=Nullability.NON_NONE, dict_shape=iter_f.cursor_shape.row_shape)
        if iter_f.pair_val_shape is not None:
            return Fact(
                "VALUE", null=Nullability.NON_NONE,
                tuple_items=(TOP, Fact("VALUE", null=Nullability.NON_NONE, dict_shape=iter_f.pair_val_shape)),
            )
        return TOP

    def _eval_expr(self, expr: ast.AST, env: Dict[str, Fact], mod: ModuleInfo, fn: Optional[FunctionInfo]) -> Fact:
        if isinstance(expr, ast.Constant):
            if expr.value is None:
                return NONE_FACT
            return NON_NONE_TRUTHY if bool(expr.value) else NON_NONE_FALSY

        if isinstance(expr, ast.Name):
            if expr.id in env:
                return env[expr.id]
            if expr.id in ("True", "False"):
                return NON_NONE_TRUTHY if expr.id == "True" else NON_NONE_FALSY
            if expr.id == "None":
                return NONE_FACT
            scope = fn.scope if fn is not None else mod.scope
            owner_scope = scope.binding_scope(expr.id)
            if owner_scope is None:
                return NON_NONE_TRUTHY
            if owner_scope.kind == "module":
                gf = self._read(("global", mod.rel, expr.id))
                if not gf.is_bottom():
                    return gf
                syms = self.program.index.module_symbols(mod.name, expr.id)
                if syms:
                    for sym in syms:
                        if sym.kind == "var":
                            src_mod = self.program.index.by_name.get(sym.module)
                            if src_mod is not None:
                                sgf = self._read(("global", src_mod.rel, sym.name))
                                if not sgf.is_bottom():
                                    return sgf
                                return TOP if self.extract_mode else BOTTOM
                        elif sym.kind in (DEF, CLASS, MODULE):
                            return NON_NONE_TRUTHY
                return TOP if self.extract_mode else BOTTOM
            if owner_scope.kind == "function":
                outer_fn = self.program.functions.get(id(owner_scope.node))
                if outer_fn is not None:
                    lf = self._read(("local", outer_fn.qual, expr.id))
                    if not lf.is_bottom():
                        return lf
                    return TOP if self.extract_mode else BOTTOM
            return TOP

        if isinstance(expr, ast.Lambda):
            return NON_NONE_TRUTHY

        if isinstance(expr, ast.JoinedStr):
            has_nonempty = False
            for v in expr.values:
                if isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value:
                    has_nonempty = True
                elif isinstance(v, ast.FormattedValue):
                    self._eval_expr(v.value, env, mod, fn)
            return NON_NONE_TRUTHY if has_nonempty else NON_NONE_FACT

        if isinstance(expr, (ast.BinOp, ast.UnaryOp)):
            for child in ast.iter_child_nodes(expr):
                if isinstance(child, ast.expr):
                    self._eval_expr(child, env, mod, fn)
            return NON_NONE_FACT

        if isinstance(expr, ast.Compare):
            return self._eval_compare(expr, env, mod, fn)

        if isinstance(expr, ast.BoolOp):
            return self._eval_boolop(expr, env, mod, fn)

        if isinstance(expr, ast.IfExp):
            t_env, f_env = self._narrow_condition(expr.test, env, mod, fn)
            bf = self._eval_expr(expr.body, t_env, mod, fn)
            of = self._eval_expr(expr.orelse, f_env, mod, fn)
            return join_fact(bf, of)

        if isinstance(expr, ast.Dict):
            return self._eval_dict_literal(expr, env, mod, fn)

        if isinstance(expr, ast.List):
            if not expr.elts:
                return EMPTY_LIST_FACT
            elem_facts = [self._eval_expr(e, env, mod, fn) for e in expr.elts]
            if all(ef.kind == "VALUE" and ef.dict_shape is not None for ef in elem_facts):
                acc = elem_facts[0].dict_shape
                assert acc is not None
                for ef in elem_facts[1:]:
                    assert ef.dict_shape is not None
                    acc = acc.join(ef.dict_shape)
                return Fact("VALUE", null=Nullability.NON_NONE, row_list_shape=RowListShape(acc), truthy=True)
            return NON_NONE_TRUTHY

        if isinstance(expr, ast.Tuple):
            if not expr.elts:
                return NON_NONE_FALSY
            elem_facts = [self._eval_expr(e, env, mod, fn) for e in expr.elts]
            ti = tuple(_strip_tuple(ef) for ef in elem_facts) if len(elem_facts) <= 8 else None
            return Fact("VALUE", null=Nullability.NON_NONE, truthy=True, tuple_items=ti)

        if isinstance(expr, ast.Set):
            for e in expr.elts:
                self._eval_expr(e, env, mod, fn)
            return NON_NONE_TRUTHY if expr.elts else NON_NONE_FALSY

        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            comp_env = self._eval_comprehension_gens(expr.generators, env, mod, fn)
            elt_f = self._eval_expr(expr.elt, comp_env, mod, fn)
            if isinstance(expr, ast.ListComp) and elt_f.kind == "VALUE" and elt_f.dict_shape is not None:
                return Fact("VALUE", null=Nullability.NON_NONE, row_list_shape=RowListShape(elt_f.dict_shape))
            return NON_NONE_FACT

        if isinstance(expr, ast.DictComp):
            comp_env = self._eval_comprehension_gens(expr.generators, env, mod, fn)
            self._eval_expr(expr.key, comp_env, mod, fn)
            val_f = self._eval_expr(expr.value, comp_env, mod, fn)
            if val_f.kind == "VALUE" and val_f.dict_shape is not None:
                return Fact("VALUE", null=Nullability.NON_NONE, dict_val_shape=val_f.dict_shape)
            return NON_NONE_FACT

        if isinstance(expr, ast.Subscript):
            return self._eval_subscript(expr, env, mod, fn)

        if isinstance(expr, ast.Attribute):
            return self._eval_attribute(expr, env, mod, fn)

        if isinstance(expr, ast.Call):
            return self._eval_call(expr, env, mod, fn)

        if isinstance(expr, ast.Starred):
            return self._eval_expr(expr.value, env, mod, fn)

        if isinstance(expr, ast.NamedExpr):
            vf = self._eval_expr(expr.value, env, mod, fn)
            if isinstance(expr.target, ast.Name):
                env[expr.target.id] = vf
            return vf

        if isinstance(expr, (ast.Yield, ast.YieldFrom, ast.Await)):
            if expr.value is not None:
                self._eval_expr(expr.value, env, mod, fn)
            return TOP

        return TOP

    def _eval_comprehension_gens(
        self, generators: Sequence[ast.comprehension], env: Dict[str, Fact], mod: ModuleInfo, fn: Optional[FunctionInfo]
    ) -> Dict[str, Fact]:
        comp_env = dict(env)
        for gen in generators:
            iter_f = self._eval_expr(gen.iter, comp_env, mod, fn)
            elem_f = self._iter_elem_fact(iter_f)
            self._bind_target(gen.target, elem_f, comp_env, mod, fn, is_module=False, assigned_locals=None)
            for if_expr in gen.ifs:
                comp_env, _ = self._narrow_condition(if_expr, comp_env, mod, fn)
        return comp_env

    def _eval_dict_literal(
        self, expr: ast.Dict, env: Dict[str, Fact], mod: ModuleInfo, fn: Optional[FunctionInfo]
    ) -> Fact:
        must: Set[str] = set()
        may: Optional[Set[str]] = set()
        nonnull: Set[str] = set()
        prov: Set[str] = {"Literal"}
        src_name = fn.qual.split("::", 1)[1] if fn is not None else mod.rel
        sources: Set[str] = {f"Dict:{src_name}"}
        col_types: Dict[str, str] = {}
        key_row_lists: Dict[str, RowListShape] = {}

        for k_node, v_node in zip(expr.keys, expr.values):
            vf = self._eval_expr(v_node, env, mod, fn)
            if k_node is None:
                if vf.is_bottom() and not self.extract_mode:
                    continue
                if vf.kind == "VALUE" and vf.dict_shape is not None:
                    ods = vf.dict_shape
                    must |= set(ods.must_keys)
                    if may is None or ods.may_keys is None:
                        may = None
                    else:
                        may |= set(ods.may_keys)
                    if ods.may_keys is None:
                        nonnull = set(ods.nonnull_keys)
                    else:
                        nonnull = (nonnull - (ods.may_keys - ods.nonnull_keys)) | set(ods.nonnull_keys)
                    prov |= set(ods.provenance)
                    sources |= set(ods.sources)
                    for ck, ct in ods.col_types:
                        col_types[ck] = ct
                    for rk, rls in ods.key_row_lists:
                        key_row_lists[rk] = rls
                else:
                    may = None
                    nonnull.clear()
                    prov.add("Unknown")
            else:
                self._eval_expr(k_node, env, mod, fn)
                ks = _const_str(k_node)
                if ks is not None:
                    must.add(ks)
                    if may is not None:
                        may.add(ks)
                    if vf.is_bottom() or vf.is_non_none():
                        nonnull.add(ks)
                    else:
                        nonnull.discard(ks)
                    if vf.kind == "VALUE" and vf.row_list_shape is not None:
                        key_row_lists[ks] = vf.row_list_shape
                    else:
                        key_row_lists.pop(ks, None)
                else:
                    may = None
                    if not (vf.is_bottom() or vf.is_non_none()):
                        nonnull.clear()

        ds = DictShape(
            must_keys=frozenset(must),
            may_keys=frozenset(may) if may is not None else None,
            nonnull_keys=frozenset(nonnull) & frozenset(must),
            provenance=frozenset(prov),
            sources=_cap_sources(sources),
            col_types=tuple(sorted((k, v) for k, v in col_types.items() if k in must)),
            key_row_lists=tuple(sorted((k, v) for k, v in key_row_lists.items() if k in must)),
        )
        truthy = True if must else (False if (not expr.keys) else None)
        return Fact("VALUE", null=Nullability.NON_NONE, dict_shape=ds, truthy=truthy)

    def _eval_boolop(self, expr: ast.BoolOp, env: Dict[str, Fact], mod: ModuleInfo, fn: Optional[FunctionInfo]) -> Fact:
        if isinstance(expr.op, ast.Or):
            cur_env = dict(env)
            vals: List[Fact] = []
            for idx, v in enumerate(expr.values):
                vf = self._eval_expr(v, cur_env, mod, fn)
                vals.append(vf)
                if self.extract_mode and idx == 0 and len(expr.values) == 2 and fn is not None:
                    self._check_notnull_or_guard(expr, v, expr.values[1], vf, fn)
                _, cur_env = self._narrow_condition(v, cur_env, mod, fn)

            acc: Optional[Fact] = None
            for i, vf in enumerate(vals):
                is_last = i == len(vals) - 1
                if vf.kind == "VALUE" and vf.truthy is True:
                    return vf if acc is None else join_fact(acc, vf)
                if vf.kind == "VALUE" and vf.truthy is False and not is_last:
                    continue
                if is_last:
                    return vf if acc is None else join_fact(acc, vf)
                short_f = narrow_non_none(vf)
                acc = short_f if acc is None else join_fact(acc, short_f)
            return acc if acc is not None else TOP

        if isinstance(expr.op, ast.And):
            cur_env = dict(env)
            vals = []
            for v in expr.values:
                vf = self._eval_expr(v, cur_env, mod, fn)
                vals.append(vf)
                cur_env, _ = self._narrow_condition(v, cur_env, mod, fn)
            acc = None
            for i, vf in enumerate(vals):
                is_last = i == len(vals) - 1
                if vf.kind == "VALUE" and vf.truthy is False:
                    return vf if acc is None else join_fact(acc, vf)
                if vf.kind == "VALUE" and vf.truthy is True and not is_last:
                    continue
                if is_last:
                    return vf if acc is None else join_fact(acc, vf)
                acc = vf if acc is None else join_fact(acc, vf)
            return acc if acc is not None else TOP

        return TOP

    def _eval_compare(self, expr: ast.Compare, env: Dict[str, Fact], mod: ModuleInfo, fn: Optional[FunctionInfo]) -> Fact:
        lhs_f = self._eval_expr(expr.left, env, mod, fn)
        comp_facts = [self._eval_expr(c, env, mod, fn) for c in expr.comparators]
        if self.extract_mode and fn is not None and len(expr.ops) == 1 and len(expr.comparators) == 1:
            op = expr.ops[0]
            if isinstance(op, (ast.Is, ast.IsNot)):
                checked_node: Optional[ast.AST] = None
                checked_fact: Optional[Fact] = None
                if _is_const_none(expr.comparators[0]):
                    checked_node = expr.left
                    checked_fact = lhs_f
                elif _is_const_none(expr.left):
                    checked_node = expr.comparators[0]
                    checked_fact = comp_facts[0]
                if checked_node is not None and checked_fact is not None:
                    self._check_notnull_is_none_guard(expr, checked_node, checked_fact, fn)
        return NON_NONE_FACT

    def _eval_subscript(self, expr: ast.Subscript, env: Dict[str, Fact], mod: ModuleInfo, fn: Optional[FunctionInfo]) -> Fact:
        val_f = self._eval_expr(expr.value, env, mod, fn)
        sl = _subscript_slice(expr)
        self._eval_expr(sl, env, mod, fn)
        if val_f.is_bottom() and not self.extract_mode:
            return BOTTOM
        if isinstance(sl, ast.Slice):
            if val_f.kind == "VALUE" and val_f.row_list_shape is not None:
                return Fact("VALUE", null=Nullability.NON_NONE, row_list_shape=val_f.row_list_shape)
            return NON_NONE_FACT

        if val_f.kind == "VALUE" and val_f.row_list_shape is not None:
            return Fact("VALUE", null=Nullability.NON_NONE, dict_shape=val_f.row_list_shape.elem_shape)

        if (val_f.kind == "VALUE" and val_f.tuple_items is not None
                and isinstance(sl, ast.Constant) and isinstance(sl.value, int)):
            try:
                return val_f.tuple_items[sl.value]
            except IndexError:
                return TOP

        ks = _const_str(sl)
        if ks is not None and val_f.kind == "VALUE" and val_f.dict_shape is not None:
            ds = val_f.dict_shape
            rls = ds.row_list_for_key(ks)
            if rls is not None and val_f.null == Nullability.NON_NONE:
                return Fact("VALUE", null=Nullability.NON_NONE, row_list_shape=rls)
            if ks in ds.nonnull_keys and val_f.null == Nullability.NON_NONE:
                co: Optional[ColOrigin] = None
                if ds.is_sql():
                    src = next(iter(sorted(ds.sources)), "SQL")
                    co = ColOrigin(src, ks, ds.sql_type_of(ks))
                return Fact("VALUE", null=Nullability.NON_NONE, col_origin=co)
        if val_f.kind == "VALUE" and val_f.dict_val_shape is not None:
            return Fact("VALUE", null=Nullability.NON_NONE, dict_shape=val_f.dict_val_shape)
        return TOP

    def _eval_attribute(self, expr: ast.Attribute, env: Dict[str, Fact], mod: ModuleInfo, fn: Optional[FunctionInfo]) -> Fact:
        ch = _attr_chain(expr)
        if ch in EXTERNAL_DICT_ATTRS:
            return TOP

        recv_f = self._eval_expr(expr.value, env, mod, fn)
        cids = recv_f.inst_cids
        if not cids and isinstance(expr.value, ast.Name) and expr.value.id == "self" and fn and fn.owner:
            cids = frozenset({fn.owner.cid})

        if cids:
            acc: Fact = BOTTOM
            resolved_any = False
            for cid in cids:
                cls = self.program.classes.get(cid)
                if cls is None:
                    return TOP
                method = self.program.lookup(cid, expr.attr)
                if method is not None:
                    if method.kind == GETTER:
                        rf = self._read(("return", method.qual, ""))
                        if rf.is_bottom():
                            if self.extract_mode:
                                return TOP
                            continue
                        acc = join_fact(acc, rf)
                        resolved_any = True
                        continue
                    acc = join_fact(acc, NON_NONE_TRUTHY)
                    resolved_any = True
                    continue
                field_acc = BOTTOM
                for owner in cls.mro:
                    ff = self._read(("field", owner, expr.attr))
                    if not ff.is_bottom():
                        field_acc = join_fact(field_acc, ff)
                if field_acc.is_bottom():
                    if self.extract_mode:
                        return TOP
                    continue
                acc = join_fact(acc, field_acc)
                resolved_any = True
            if resolved_any and not acc.is_bottom():
                return acc
            return TOP if self.extract_mode else BOTTOM

        if isinstance(expr.value, ast.Name):
            syms = self.program.static_expr(fn.scope if fn else mod.scope, mod, expr)
            if syms:
                for sym in syms:
                    if sym.kind == "var":
                        smod = self.program.index.by_name.get(sym.module)
                        if smod is not None:
                            gf = self._read(("global", smod.rel, sym.name))
                            if not gf.is_bottom():
                                return gf
                    elif sym.kind in (DEF, CLASS, MODULE):
                        return NON_NONE_TRUTHY
        return TOP

    def _eval_call(self, expr: ast.Call, env: Dict[str, Fact], mod: ModuleInfo, fn: Optional[FunctionInfo]) -> Fact:
        site_key = f"{mod.rel}:{expr.lineno}"
        sql_site = self.ctx.sql_site_shapes.get(site_key)
        if sql_site is not None and isinstance(expr.func, ast.Attribute):
            smethod = sql_site.get("method")
            if expr.func.attr == smethod:
                self._eval_expr(expr.func.value, env, mod, fn)
                for a in expr.args:
                    self._eval_expr(a, env, mod, fn)
                for kw in expr.keywords:
                    self._eval_expr(kw.value, env, mod, fn)
                ds = _sql_dict_shape_from_info(sql_site, self.ctx.table_col_types)
                may_miss = bool(sql_site.get("row_may_be_missing", True))
                if smethod == "fetchone":
                    null = Nullability.MAYBE_NONE if may_miss else Nullability.NON_NONE
                    return Fact("VALUE", null=null, dict_shape=ds)
                if smethod in ("fetchall", "iter_rows"):
                    return Fact("VALUE", null=Nullability.NON_NONE, row_list_shape=RowListShape(ds))
                if smethod == "execute":
                    return Fact("VALUE", null=Nullability.NON_NONE, cursor_shape=CursorShape(ds, may_miss))
                if smethod == "fetchvalue":
                    nn = sql_site.get("nonnull_keys") or []
                    if nn and not may_miss:
                        col = nn[0]
                        src = next(iter(sorted(ds.sources)), "SQL")
                        return Fact("VALUE", null=Nullability.NON_NONE, col_origin=ColOrigin(src, col, ds.sql_type_of(col)))
                    return MAYBE_NONE_FACT

        recv_f: Optional[Fact] = None
        if isinstance(expr.func, ast.Attribute):
            recv_f = self._eval_expr(expr.func.value, env, mod, fn)

        arg_facts: Dict[int, Fact] = {}
        for a in expr.args:
            arg_facts[id(a)] = self._eval_expr(a, env, mod, fn)
        for kw in expr.keywords:
            arg_facts[id(kw.value)] = self._eval_expr(kw.value, env, mod, fn)

        if isinstance(expr.func, ast.Attribute) and recv_f is not None and recv_f.kind == "VALUE" and recv_f.cursor_shape is not None:
            cs = recv_f.cursor_shape
            if expr.func.attr == "fetchone":
                null = Nullability.MAYBE_NONE if cs.row_may_be_missing else Nullability.NON_NONE
                return Fact("VALUE", null=null, dict_shape=cs.row_shape)
            if expr.func.attr == "fetchall":
                return Fact("VALUE", null=Nullability.NON_NONE, row_list_shape=RowListShape(cs.row_shape))

        if isinstance(expr.func, ast.Attribute) and recv_f is not None and recv_f.kind == "VALUE" and recv_f.dict_shape is not None:
            attr = expr.func.attr
            ds = recv_f.dict_shape
            if attr == "get":
                ks = _const_str(expr.args[0]) if expr.args else None
                if self.extract_mode and fn is not None and ks is not None:
                    self._check_must_key_get(expr, ks, recv_f, fn)
                if ks is not None and ks in ds.nonnull_keys and recv_f.null == Nullability.NON_NONE:
                    co: Optional[ColOrigin] = None
                    if ds.is_sql():
                        src = next(iter(sorted(ds.sources)), "SQL")
                        co = ColOrigin(src, ks, ds.sql_type_of(ks))
                    return Fact("VALUE", null=Nullability.NON_NONE, col_origin=co)
                return TOP
            if attr == "copy" and not expr.args and not expr.keywords:
                return Fact("VALUE", null=Nullability.NON_NONE, dict_shape=ds)
            if attr in ("pop", "clear", "popitem", "update", "setdefault") and isinstance(expr.func.value, ast.Name):
                vname = expr.func.value.id
                if attr == "pop":
                    k = _const_str(expr.args[0]) if expr.args else None
                    new_ds = ds.with_deleted_key(k)
                    env[vname] = Fact("VALUE", null=recv_f.null, dict_shape=new_ds, inst_cids=recv_f.inst_cids)
                    return TOP
                if attr in ("clear", "popitem"):
                    new_ds = ds.with_deleted_key(None)
                    env[vname] = Fact("VALUE", null=recv_f.null, dict_shape=new_ds, inst_cids=recv_f.inst_cids)
                    return NONE_FACT if attr == "clear" else NON_NONE_FACT
                if attr == "update":
                    other_ds = None
                    if len(expr.args) == 1 and not expr.keywords:
                        af = arg_facts[id(expr.args[0])]
                        if af.kind == "VALUE" and af.dict_shape is not None:
                            other_ds = af.dict_shape
                    new_ds = ds.with_update(other_ds)
                    env[vname] = Fact("VALUE", null=recv_f.null, dict_shape=new_ds, inst_cids=recv_f.inst_cids)
                    return NONE_FACT
                if attr == "setdefault":
                    k = _const_str(expr.args[0]) if expr.args else None
                    if k is not None and k not in ds.must_keys:
                        dft_nn = len(expr.args) >= 2 and arg_facts[id(expr.args[1])].is_non_none()
                        new_ds = ds.with_set_key(k, dft_nn)
                        env[vname] = Fact("VALUE", null=recv_f.null, dict_shape=new_ds, inst_cids=recv_f.inst_cids)
                    return TOP

        if isinstance(expr.func, ast.Attribute) and recv_f is not None and recv_f.kind == "VALUE":
            if recv_f.row_list_shape is not None and expr.func.attr == "copy" and not expr.args and not expr.keywords:
                return Fact("VALUE", null=Nullability.NON_NONE, row_list_shape=recv_f.row_list_shape)
            if recv_f.dict_val_shape is not None:
                if expr.func.attr == "values" and not expr.args and not expr.keywords:
                    return Fact("VALUE", null=Nullability.NON_NONE, row_list_shape=RowListShape(recv_f.dict_val_shape))
                if expr.func.attr == "items" and not expr.args and not expr.keywords:
                    return Fact("VALUE", null=Nullability.NON_NONE, pair_val_shape=recv_f.dict_val_shape)
                if expr.func.attr == "get":
                    if len(expr.args) == 1 and not expr.keywords:
                        return Fact("VALUE", null=Nullability.MAYBE_NONE, dict_shape=recv_f.dict_val_shape)
                    if len(expr.args) == 2 and _is_const_none(expr.args[1]):
                        return Fact("VALUE", null=Nullability.MAYBE_NONE, dict_shape=recv_f.dict_val_shape)
                if expr.func.attr == "copy" and not expr.args and not expr.keywords:
                    return Fact("VALUE", null=Nullability.NON_NONE, dict_val_shape=recv_f.dict_val_shape)

        span = node_span(expr)
        resolved_refs = self.prod_calls_by_span.get((mod.rel, span))
        if resolved_refs:
            if len(resolved_refs) == 1 and resolved_refs[0].target in TABLE_ROW_READERS:
                t_idx = TABLE_ROW_READERS[resolved_refs[0].target]
                t_arg: Optional[ast.expr] = expr.args[t_idx] if len(expr.args) > t_idx else None
                if t_arg is None:
                    for kw in expr.keywords:
                        if kw.arg == "name":
                            t_arg = kw.value
                            break
                tname = _const_str(t_arg)
                if tname is not None:
                    tds = _sql_table_dict_shape(tname, self.ctx.sql_schema)
                    if tds is not None:
                        target_fn = self.program.by_qual.get(resolved_refs[0].target)
                        if target_fn is not None and target_fn.signature is not None:
                            self._propagate_call_args(target_fn, resolved_refs[0].binding, arg_facts, env, mod, fn)
                        return Fact("VALUE", null=Nullability.NON_NONE, row_list_shape=RowListShape(tds))
            ret_acc: Fact = BOTTOM
            ctor_cids: Set[str] = set()
            for ref in resolved_refs:
                target_fn = self.program.by_qual.get(ref.target)
                if target_fn is None or target_fn.signature is None:
                    ret_acc = TOP
                    continue
                self._propagate_call_args(target_fn, ref.binding, arg_facts, env, mod, fn)
                if ref.kind == CONSTRUCTOR and target_fn.owner is not None:
                    ctor_cids.add(target_fn.owner.cid)
                else:
                    rf = self._read(("return", target_fn.qual, ""))
                    if not rf.is_bottom():
                        ret_acc = join_fact(ret_acc, rf)
                    elif self.extract_mode:
                        ret_acc = TOP
            if ctor_cids and ret_acc.is_bottom():
                return Fact("VALUE", null=Nullability.NON_NONE, inst_cids=frozenset(ctor_cids))
            if ctor_cids:
                return join_fact(ret_acc, Fact("VALUE", null=Nullability.NON_NONE, inst_cids=frozenset(ctor_cids)))
            if ret_acc.is_bottom():
                return TOP if self.extract_mode else BOTTOM
            return ret_acc

        scope = fn.scope if fn is not None else mod.scope
        static_syms = self.program.static_expr(scope, mod, expr.func)
        if static_syms:
            cls_cids: Set[str] = set()
            for sym in static_syms:
                if sym.kind == CLASS and id(sym.node) in self.program.class_by_node:
                    cls = self.program.class_by_node[id(sym.node)]
                    cls_cids.add(cls.cid)
                    explicit, generated = self.program.init_provider(cls.cid)
                    if explicit is None and generated is not None:
                        self._propagate_dataclass_init(generated, expr, arg_facts, env, mod, fn)
                elif sym.kind == EXTERNAL:
                    if sym.module == "dataclasses.replace" and expr.args:
                        obj_f = arg_facts[id(expr.args[0])]
                        if obj_f.kind == "VALUE" and obj_f.inst_cids:
                            for cid in obj_f.inst_cids:
                                for kw in expr.keywords:
                                    if kw.arg is not None:
                                        self._write(("field", cid, kw.arg), arg_facts[id(kw.value)])
                            return Fact("VALUE", null=Nullability.NON_NONE, inst_cids=obj_f.inst_cids)
            if cls_cids:
                return Fact("VALUE", null=Nullability.NON_NONE, inst_cids=frozenset(cls_cids))

        chain = _attr_chain(expr.func)
        if isinstance(expr.func, ast.Name):
            fname = expr.func.id
            if fname == "dict" and len(expr.args) == 1 and not expr.keywords:
                af = arg_facts[id(expr.args[0])]
                if af.kind == "VALUE" and af.dict_shape is not None:
                    return Fact("VALUE", null=Nullability.NON_NONE, dict_shape=af.dict_shape)
                return NON_NONE_FACT
            if fname in ("list", "tuple", "sorted", "reversed") and len(expr.args) == 1:
                af = arg_facts[id(expr.args[0])]
                if af.kind == "VALUE" and af.row_list_shape is not None:
                    return Fact("VALUE", null=Nullability.NON_NONE, row_list_shape=af.row_list_shape)
                return NON_NONE_FACT
            if fname in NON_NONE_BUILTINS:
                return NON_NONE_FACT

        if chain in NON_NONE_STDLIB_CALLS:
            return NON_NONE_FACT
        if chain in ("copy.copy", "copy.deepcopy", "deepcopy") and len(expr.args) == 1:
            return arg_facts[id(expr.args[0])]

        if isinstance(expr.func, ast.Attribute):
            if expr.func.attr in NONE_RETURNING_METHODS:
                return NONE_FACT
            if expr.func.attr in NON_NONE_METHODS:
                if recv_f is None or not recv_f.inst_cids:
                    return NON_NONE_FACT

        for sym in static_syms:
            if sym.kind == EXTERNAL and self.program.index.externals.mro(sym.module):
                return NON_NONE_FACT

        if not isinstance(expr.func, ast.Attribute):
            self._eval_expr(expr.func, env, mod, fn)
        return TOP

    def _propagate_call_args(
        self, target_fn: FunctionInfo, binding: Optional[Binding], arg_facts: Dict[int, Fact],
        env: Dict[str, Fact], mod: ModuleInfo, caller_fn: Optional[FunctionInfo],
    ) -> None:
        sig = target_fn.signature
        if sig is None:
            return
        if binding is None:
            for p in (*sig.positional, *sig.kwonly):
                self._write(("param", target_fn.qual, p), TOP)
            return

        passed_names: Set[str] = set()
        for pname, arg_expr in binding.arguments:
            passed_names.add(pname)
            if isinstance(arg_expr, ast.Starred):
                self._write(("param", target_fn.qual, pname), TOP)
            else:
                af = arg_facts.get(id(arg_expr))
                if af is None:
                    af = self._eval_expr(arg_expr, env, mod, caller_fn)
                self._write(("param", target_fn.qual, pname), af)

        for pname in binding.defaulted:
            dft_expr = sig.defaults.get(pname)
            if dft_expr is not None:
                dft_fact = self._eval_default_expr(dft_expr, target_fn.module)
                self._write(("param", target_fn.qual, pname), dft_fact)
            else:
                self._write(("param", target_fn.qual, pname), TOP)

        if not binding.decidable:
            all_p = list(sig.positional) + list(sig.kwonly)
            if binding.receiver is not None and all_p and all_p[0] == binding.receiver:
                all_p = all_p[1:]
            for pname in all_p:
                if pname not in passed_names:
                    self._write(("param", target_fn.qual, pname), TOP)

    def _propagate_dataclass_init(
        self, cls: ClassInfo, expr: ast.Call, arg_facts: Dict[int, Fact],
        env: Dict[str, Fact], mod: ModuleInfo, caller_fn: Optional[FunctionInfo],
    ) -> None:
        fields = self.program.init_fields(cls.cid)
        fsig = field_signature([(name, default) for name, default, _owner in fields])
        binding = bind(fsig, expr.args, expr.keywords, bound=True)
        owners = {name: owner for name, _default, owner in fields}
        defaults = {name: default for name, default, _owner in fields}
        passed: Set[str] = set()
        for fname, arg_expr in binding.arguments:
            passed.add(fname)
            if isinstance(arg_expr, ast.Starred):
                self._write(("field", owners[fname], fname), TOP)
            else:
                af = arg_facts.get(id(arg_expr))
                if af is None:
                    af = self._eval_expr(arg_expr, env, mod, caller_fn)
                self._write(("field", owners[fname], fname), af)
        for fname in binding.defaulted:
            dft = defaults.get(fname)
            if dft is not None:
                self._write(("field", owners[fname], fname), self._eval_default_expr(dft, cls.module))
            else:
                self._write(("field", owners[fname], fname), TOP)
        if not binding.decidable:
            for fname, _d, owner in fields:
                if fname not in passed:
                    self._write(("field", owner, fname), TOP)

    def _eval_default_expr(self, expr: ast.expr, mod: ModuleInfo) -> Fact:
        if isinstance(expr, ast.Constant):
            if expr.value is None:
                return NONE_FACT
            return NON_NONE_TRUTHY if bool(expr.value) else NON_NONE_FALSY
        if isinstance(expr, ast.List) and not expr.elts:
            return EMPTY_LIST_FACT
        if isinstance(expr, (ast.Tuple, ast.Dict, ast.List, ast.Set)):
            return NON_NONE_FACT
        if isinstance(expr, ast.Call):
            ch = _attr_chain(expr.func)
            if ch.endswith("field"):
                for kw in expr.keywords:
                    if kw.arg == "default":
                        return self._eval_default_expr(kw.value, mod)
                    if kw.arg == "default_factory":
                        return NON_NONE_FACT
        return TOP

    # --- Finding Extractors ---

    def _record_hit(self, key: Tuple[Any, ...], hit: Dict[str, Any]) -> None:
        if key not in self._seen_hit_keys:
            self._seen_hit_keys.add(key)
            self.hits.append(hit)

    _SAFE_DEFAULT_BUILTINS = frozenset({
        "None", "True", "False", "int", "str", "float", "bool", "bytes",
        "list", "dict", "set", "tuple", "frozenset", "object",
    })

    @classmethod
    def _is_name_provably_bound_in_scope(
        cls,
        name: str,
        use_lineno: int,
        fn_node: Optional[ast.AST],
        mod_tree: Optional[ast.Module],
    ) -> bool:
        """Return True iff `name` is provably bound before `use_lineno` (safe builtin, parameter,
        unconditional local binding before use, or module top-level binding).
        """
        if name in cls._SAFE_DEFAULT_BUILTINS:
            return True
        if isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = {
                a.arg for a in (
                    *getattr(fn_node.args, "posonlyargs", []),
                    *fn_node.args.args,
                    *fn_node.args.kwonlyargs,
                )
            }
            if fn_node.args.vararg:
                params.add(fn_node.args.vararg.arg)
            if fn_node.args.kwarg:
                params.add(fn_node.args.kwarg.arg)
            if name in params:
                return True
            # Check unconditional top-level statements in fn_node.body BEFORE use_lineno
            for st in fn_node.body:
                if getattr(st, "lineno", 0) >= use_lineno:
                    break
                if isinstance(st, ast.Assign):
                    for t in st.targets:
                        if isinstance(t, ast.Name) and t.id == name:
                            return True
                        if isinstance(t, ast.Tuple) and any(isinstance(e, ast.Name) and e.id == name for e in t.elts):
                            return True
                elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.target.id == name and st.value is not None:
                    return True
                elif isinstance(st, (ast.Import, ast.ImportFrom)):
                    for al in st.names:
                        if (al.asname or al.name.split(".")[0]) == name:
                            return True
                elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and st.name == name:
                    return True
        if mod_tree is not None:
            for st in mod_tree.body:
                if isinstance(st, ast.Assign):
                    for t in st.targets:
                        if isinstance(t, ast.Name) and t.id == name:
                            return True
                elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.target.id == name and st.value is not None:
                    return True
                elif isinstance(st, (ast.Import, ast.ImportFrom)):
                    for al in st.names:
                        if (al.asname or al.name.split(".")[0]) == name:
                            return True
                elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and st.name == name:
                    return True
        return False

    @classmethod
    def _is_pure_default_expr(
        cls,
        expr: ast.expr,
        fn_node: Optional[ast.AST] = None,
        mod_tree: Optional[ast.Module] = None,
    ) -> bool:
        """Return True iff default argument in `.get(k, default)` is provably bound in scope,
        has zero side effects, and cannot raise.
        """
        if isinstance(expr, ast.Constant):
            return True
        if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub, ast.Not)):
            return isinstance(expr.operand, ast.Constant)
        if isinstance(expr, ast.Name):
            if fn_node is None and mod_tree is None:
                return expr.id in cls._SAFE_DEFAULT_BUILTINS
            return cls._is_name_provably_bound_in_scope(expr.id, getattr(expr, "lineno", 0), fn_node, mod_tree)
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)) and not expr.elts:
            return True
        if isinstance(expr, ast.Dict) and not expr.keys:
            return True
        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            return all(cls._is_pure_default_expr(e, fn_node, mod_tree) for e in expr.elts)
        if isinstance(expr, ast.Dict):
            return all(
                k is not None
                and cls._is_pure_default_expr(k, fn_node, mod_tree)
                and cls._is_pure_default_expr(v, fn_node, mod_tree)
                for k, v in zip(expr.keys, expr.values)
            )
        return False

    _READONLY_BUILTIN_CALLS = frozenset({"len", "bool", "isinstance", "type", "repr", "str", "dict", "tuple", "list", "set", "sorted"})

    @classmethod
    def _collect_local_aliases(cls, fn_node: ast.AST, recv_name: str) -> Set[str]:
        aliases: Set[str] = {recv_name}
        changed = True
        while changed:
            changed = False
            for sub in _walk_fn_body(fn_node):
                if isinstance(sub, ast.Assign) and isinstance(sub.value, ast.Name):
                    rhs = sub.value.id
                    for t in sub.targets:
                        if isinstance(t, ast.Name):
                            if rhs in aliases and t.id not in aliases:
                                aliases.add(t.id)
                                changed = True
                            elif t.id in aliases and rhs not in aliases:
                                aliases.add(rhs)
                                changed = True
                elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name) and isinstance(sub.value, ast.Name):
                    if sub.value.id in aliases and sub.target.id not in aliases:
                        aliases.add(sub.target.id)
                        changed = True
                    elif sub.target.id in aliases and sub.value.id not in aliases:
                        aliases.add(sub.value.id)
                        changed = True
        return aliases

    @classmethod
    def _has_alias_key_deletion_or_escape(
        cls,
        fn_node: ast.AST,
        recv_name: Optional[str],
        key_str: str,
        use_lineno: int = 10**9,
    ) -> bool:
        """Conservatively detect:
        1. `del alias[k]`, `alias.pop(k)`, `alias.popitem()`, or `alias.clear()` on recv_name or any local alias.
        2. Alias escaping before/at `use_lineno` into an arbitrary function/method call, container store,
           attribute store, or nested closure (which could delete or mutate keys!).
        """
        if not recv_name:
            return False
        aliases = cls._collect_local_aliases(fn_node, recv_name)
        for sub in _walk_fn_body(fn_node):
            if isinstance(sub, ast.Delete):
                for t in sub.targets:
                    if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id in aliases:
                        dk = _const_str(_subscript_slice(t))
                        if dk is None or dk == key_str:
                            return True
            elif isinstance(sub, ast.Call):
                if isinstance(sub.func, ast.Attribute) and isinstance(sub.func.value, ast.Name) and sub.func.value.id in aliases:
                    if sub.func.attr in ("clear", "popitem"):
                        return True
                    if sub.func.attr == "pop":
                        pk = _const_str(sub.args[0]) if sub.args else None
                        if pk is None or pk == key_str:
                            return True
                # Escape via call argument (before or at use_lineno, or inside a loop!)
                callee_name = sub.func.id if isinstance(sub.func, ast.Name) else ""
                if callee_name not in cls._READONLY_BUILTIN_CALLS:
                    for a in list(sub.args) + [kw.value for kw in sub.keywords]:
                        if isinstance(a, ast.Name) and a.id in aliases:
                            if getattr(sub, "lineno", 0) <= use_lineno:
                                return True
            elif isinstance(sub, ast.Assign):
                # Storing alias into an attribute (`self.x = alias`) or external container (`bag[k] = alias`)
                if isinstance(sub.value, ast.Name) and sub.value.id in aliases and getattr(sub, "lineno", 0) <= use_lineno:
                    for t in sub.targets:
                        if isinstance(t, (ast.Attribute, ast.Subscript)):
                            return True
            elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                # Captured by nested closure
                for inner in ast.walk(sub):
                    if isinstance(inner, ast.Name) and inner.id in aliases:
                        return True
        return False

    @classmethod
    def _has_alias_key_deletion(cls, fn_node: ast.AST, recv_name: Optional[str], key_str: str) -> bool:
        """Backward-compatible wrapper checking alias key deletion or escape."""
        return cls._has_alias_key_deletion_or_escape(fn_node, recv_name, key_str)

    @staticmethod
    def _is_fn_param(fn_node: ast.AST, name: str) -> bool:
        if not isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return False
        params = {
            a.arg for a in (
                *getattr(fn_node.args, "posonlyargs", []),
                *fn_node.args.args,
                *fn_node.args.kwonlyargs,
            )
        }
        if fn_node.args.vararg:
            params.add(fn_node.args.vararg.arg)
        if fn_node.args.kwarg:
            params.add(fn_node.args.kwarg.arg)
        return name in params

    @staticmethod
    def _is_bound_locally_in_fn(fn_node: ast.AST, name: str, before_lineno: int) -> bool:
        """Return True iff `name` is assigned/bound inside `fn_node` (local dict, for-loop/comp row var, etc.)."""
        for sub in _walk_fn_body(fn_node):
            ln = getattr(sub, "lineno", 0)
            if ln > before_lineno:
                continue
            if isinstance(sub, ast.Assign):
                for t in sub.targets:
                    if isinstance(t, ast.Name) and t.id == name:
                        return True
                    if isinstance(t, ast.Tuple) and any(isinstance(e, ast.Name) and e.id == name for e in t.elts):
                        return True
            elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name) and sub.target.id == name:
                return True
            elif isinstance(sub, (ast.For, ast.AsyncFor)):
                for inner in ast.walk(sub.target):
                    if isinstance(inner, ast.Name) and inner.id == name:
                        return True
            elif isinstance(sub, ast.comprehension):
                for inner in ast.walk(sub.target):
                    if isinstance(inner, ast.Name) and inner.id == name:
                        return True
        return False

    def _check_must_key_get(self, call: ast.Call, key_str: str, recv_f: Fact, fn: FunctionInfo) -> None:
        ds = recv_f.dict_shape
        if ds is None or not ds.is_internal():
            return
        if key_str not in ds.must_keys:
            return
        # Tighten to strict same-function non-escaping unmodified dicts / direct projections:
        # bail out on function parameters or non-local receivers that may be aliased/mutated externally!
        recv_node = call.func.value if isinstance(call.func, ast.Attribute) else None
        recv_name = recv_node.id if isinstance(recv_node, ast.Name) else None
        if recv_name is not None:
            if self._is_fn_param(fn.node, recv_name):
                return
            if not self._is_bound_locally_in_fn(fn.node, recv_name, call.lineno):
                return
            if self._has_alias_key_deletion_or_escape(fn.node, recv_name, key_str, use_lineno=call.lineno):
                return
        elif not isinstance(recv_node, ast.Dict):
            # Non-Name, non-literal receiver (e.g. arbitrary attribute/call result) -> bail out unless direct dict literal
            return
        # Skip if default argument is not provably bound in scope or may have side effects/raise
        default_expr: Optional[ast.expr] = None
        if len(call.args) >= 2:
            default_expr = call.args[1]
        else:
            for kw in call.keywords:
                if kw.arg == "default":
                    default_expr = kw.value
                    break
        mod_tree = fn.module.tree if fn.module is not None else None
        if default_expr is not None and not self._is_pure_default_expr(default_expr, fn.node, mod_tree):
            return
        rel = fn.rel
        lines = self.ctx.lines_by_rel.get(rel, [])
        sym = fn.qual.split("::", 1)[1]
        bucket = common.bucket_of(rel, self.ctx.changed)
        key_is_nonnull = key_str in ds.nonnull_keys
        prov_list = sorted(ds.provenance)
        src_list = sorted(ds.sources)
        recv_src = _attr_chain(call.func.value) if isinstance(call.func, ast.Attribute) else "expr"
        if not recv_src:
            recv_src = "dict_expr"
        self._record_hit(
            ("v5_must_key_redundant_get", rel, call.lineno, call.col_offset, key_str),
            {
                "rule": "v5_must_key_redundant_get",
                "motif": "F",
                "tier": "medium",
                "path": rel,
                "line": call.lineno,
                "col": call.col_offset,
                "symbol": sym,
                "bucket": bucket,
                "key": key_str,
                "key_is_nonnull": key_is_nonnull,
                "provenance": prov_list,
                "sources": src_list,
                "detail": (
                    f"Must-Key 实证: `{recv_src}` 来自 {'/'.join(src_list)}（provenance={prov_list}）"
                    f"必含键 `{key_str}`（同函数未逃逸字典、key_is_nonnull={key_is_nonnull}、无别名删键且默认值在作用域内绑定无副作用），仍写 `.get({key_str!r}, ...)`"
                ),
                "snippet": common.snippet_at(lines, call.lineno),
            },
        )

    @classmethod
    def _has_row_mutation_or_helper_transform(cls, fn_node: ast.AST, checked_node: ast.AST, cmp_lineno: int, col_name: str) -> bool:
        """Return True if the checked non-null projection is NOT a strict same-function unmodified direct
        projection (e.g., parameter, row/container mutated or escaped to a mutating helper before `cmp_lineno`).
        """
        row_var: Optional[str] = None
        if isinstance(checked_node, ast.Subscript) and isinstance(checked_node.value, ast.Name):
            row_var = checked_node.value.id
        elif isinstance(checked_node, ast.Call) and isinstance(checked_node.func, ast.Attribute) and checked_node.func.attr == "get":
            if isinstance(checked_node.func.value, ast.Name):
                row_var = checked_node.func.value.id
        elif isinstance(checked_node, ast.Name):
            vname = checked_node.id
            if cls._is_fn_param(fn_node, vname):
                return True
            if not cls._is_bound_locally_in_fn(fn_node, vname, cmp_lineno):
                return True
            # Verify vname's assignment is a direct projection (subscript / .get / direct fetchvalue), not transformed by a helper
            direct_ok = False
            for sub in _walk_fn_body(fn_node):
                if getattr(sub, "lineno", 0) >= cmp_lineno:
                    continue
                if isinstance(sub, ast.Assign) and len(sub.targets) == 1 and isinstance(sub.targets[0], ast.Name) and sub.targets[0].id == vname:
                    if isinstance(sub.value, ast.Subscript) and isinstance(sub.value.value, ast.Name):
                        row_var = sub.value.value.id
                        direct_ok = True
                    elif isinstance(sub.value, ast.Call) and isinstance(sub.value.func, ast.Attribute):
                        if sub.value.func.attr == "get" and isinstance(sub.value.func.value, ast.Name):
                            row_var = sub.value.func.value.id
                            direct_ok = True
                        elif sub.value.func.attr == "fetchvalue":
                            direct_ok = True
                    else:
                        # Reassigned via arbitrary helper/transform -> bail out!
                        return True
            if not direct_ok:
                return True
        else:
            return True

        if not row_var:
            return False
        if cls._is_fn_param(fn_node, row_var):
            return True
        if not cls._is_bound_locally_in_fn(fn_node, row_var, cmp_lineno):
            return True

        # Track row_var aliases AND any container var it iterates over (e.g. `for row in req_rows:`)
        tracked: Set[str] = cls._collect_local_aliases(fn_node, row_var)
        for sub in _walk_fn_body(fn_node):
            if isinstance(sub, (ast.For, ast.AsyncFor)) and isinstance(sub.target, ast.Name) and sub.target.id in tracked:
                if isinstance(sub.iter, ast.Name):
                    tracked |= cls._collect_local_aliases(fn_node, sub.iter.id)
            elif isinstance(sub, ast.comprehension) and isinstance(sub.target, ast.Name) and sub.target.id in tracked:
                if isinstance(sub.iter, ast.Name):
                    tracked |= cls._collect_local_aliases(fn_node, sub.iter.id)

        # Bail out if any tracked row/container is mutated or passed to a helper call before cmp_lineno
        for sub in _walk_fn_body(fn_node):
            ln = getattr(sub, "lineno", 0)
            if ln >= cmp_lineno:
                continue
            if isinstance(sub, ast.Assign):
                for t in sub.targets:
                    if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id in tracked:
                        return True
            elif isinstance(sub, ast.Delete):
                for t in sub.targets:
                    if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id in tracked:
                        return True
            elif isinstance(sub, ast.Call):
                if isinstance(sub.func, ast.Attribute) and isinstance(sub.func.value, ast.Name) and sub.func.value.id in tracked:
                    if sub.func.attr in ("update", "pop", "popitem", "clear", "setdefault", "append", "extend", "insert"):
                        return True
                callee_name = sub.func.id if isinstance(sub.func, ast.Name) else ""
                if callee_name not in cls._READONLY_BUILTIN_CALLS:
                    for a in list(sub.args) + [kw.value for kw in sub.keywords]:
                        if isinstance(a, ast.Name) and a.id in tracked:
                            return True
        return False

    def _check_notnull_is_none_guard(
        self, cmp_node: ast.Compare, checked_node: ast.AST, checked_fact: Fact, fn: FunctionInfo
    ) -> None:
        if not checked_fact.is_non_none() or checked_fact.col_origin is None:
            return
        co = checked_fact.col_origin
        if self._has_row_mutation_or_helper_transform(fn.node, checked_node, cmp_node.lineno, co.column):
            return
        rel = fn.rel
        lines = self.ctx.lines_by_rel.get(rel, [])
        sym = fn.qual.split("::", 1)[1]
        bucket = common.bucket_of(rel, self.ctx.changed)
        expr_desc = self._short_expr_desc(checked_node)
        op_str = "is None" if isinstance(cmp_node.ops[0], ast.Is) else "is not None"
        self._record_hit(
            ("v5_notnull_col_redundant_guard", rel, cmp_node.lineno, cmp_node.col_offset, co.column),
            {
                "rule": "v5_notnull_col_redundant_guard",
                "motif": "F",
                "tier": "high",
                "gate_eligible": True,
                "guard_family": "is_none_strict",
                "path": rel,
                "line": cmp_node.lineno,
                "col": cmp_node.col_offset,
                "symbol": sym,
                "bucket": bucket,
                "guard_kind": op_str,
                "column": co.column,
                "sql_source": co.source,
                "sql_type": co.sql_type,
                "detail": (
                    f"SQL NOT NULL 跨过程实证: `{expr_desc}` 来自 {co.source}.{co.column}（NOT NULL 列，"
                    f"同函数直接投影未逃逸未改写，且行对象已收窄为非None），仍判 `{op_str}`"
                ),
                "snippet": common.snippet_at(lines, cmp_node.lineno),
            },
        )

    def _check_notnull_or_guard(
        self, bool_node: ast.BoolOp, lhs: ast.expr, rhs: ast.expr, lhs_f: Fact, fn: FunctionInfo
    ) -> None:
        """Keep `or` fallback guards SEPARATE from strict `is [not] None` gate tier
        (SQLite TEXT NOT NULL can hold non-string or empty string, so `or` is NOT strict gate-eligible!).
        """
        if not lhs_f.is_non_none() or lhs_f.col_origin is None:
            return
        co = lhs_f.col_origin
        if not isinstance(rhs, ast.Constant):
            return
        is_redundant = False
        sql_t = co.sql_type.upper()
        if isinstance(rhs.value, str) and rhs.value == "":
            if any(t in sql_t for t in ("TEXT", "CHAR", "CLOB")):
                is_redundant = True
        elif type(rhs.value) is int and rhs.value == 0:
            if "INT" in sql_t and not any(t in sql_t for t in ("REAL", "FLOAT", "DOUBLE", "NUM")):
                is_redundant = True
        elif type(rhs.value) is float and rhs.value == 0.0:
            if any(t in sql_t for t in ("REAL", "FLOAT", "DOUBLE")):
                is_redundant = True
        if not is_redundant:
            return
        rel = fn.rel
        lines = self.ctx.lines_by_rel.get(rel, [])
        sym = fn.qual.split("::", 1)[1]
        bucket = common.bucket_of(rel, self.ctx.changed)
        expr_desc = self._short_expr_desc(lhs)
        if not hasattr(self, "notnull_or_informational"):
            self.notnull_or_informational: List[Dict[str, Any]] = []
            self._seen_or_keys: Set[Tuple[Any, ...]] = set()
        key = ("v5_notnull_or_guard_informational", rel, bool_node.lineno, bool_node.col_offset, co.column)
        if key not in self._seen_or_keys:
            self._seen_or_keys.add(key)
            self.notnull_or_informational.append({
                "rule": "v5_notnull_col_redundant_guard",
                "motif": "F",
                "tier": "informational_or_guard",
                "gate_eligible": False,
                "guard_family": "or_fallback_non_gate",
                "path": rel,
                "line": bool_node.lineno,
                "col": bool_node.col_offset,
                "symbol": sym,
                "bucket": bucket,
                "guard_kind": f"or {rhs.value!r}",
                "column": co.column,
                "sql_source": co.source,
                "sql_type": co.sql_type,
                "detail": (
                    f"[非门禁提示] SQL NOT NULL `or` 兜底: `{expr_desc}` 来自 {co.source}.{co.column}（{co.sql_type} NOT NULL），"
                    f"`or {rhs.value!r}` 需另证运行时值域与空串/非字符串约束，与严格 `is [not] None` 门禁分离"
                ),
                "snippet": common.snippet_at(lines, bool_node.lineno),
            })

    @staticmethod
    def _short_expr_desc(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Subscript):
            base = _attr_chain(node.value) or "row"
            k = _const_str(_subscript_slice(node))
            return f"{base}[{k!r}]" if k is not None else f"{base}[...]"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            base = _attr_chain(node.func.value) or "row"
            k = _const_str(node.args[0]) if node.args else None
            return f"{base}.get({k!r})" if k is not None else f"{base}.get(...)"
        return _attr_chain(node) or "expr"


# ---------------------------------------------------------------------------
# 6. Post-Fixpoint M2 Extractors + NEW `v5_never_omitted_default`
# ---------------------------------------------------------------------------

def _fn_body_checks_param_none(fn_node: ast.AST, pname: str) -> Optional[int]:
    stack: List[ast.AST] = list(fn_node.body) if isinstance(fn_node, FUNCTION_NODES) else []
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Is, ast.IsNot)):
            if len(node.comparators) == 1:
                lhs, rhs = node.left, node.comparators[0]
                if (isinstance(lhs, ast.Name) and lhs.id == pname and _is_const_none(rhs)) or (
                    isinstance(rhs, ast.Name) and rhs.id == pname and _is_const_none(lhs)
                ):
                    return node.lineno
        stack.extend(ast.iter_child_nodes(node))
    return None


def _test_none_sites_for(engine: MustDataflowEngine, qual: str, pname: str) -> List[str]:
    sites: List[str] = []
    for tref in engine.test_refs_by_target.get(qual, ()):
        if tref.kind in (CALL, CONSTRUCTOR) and tref.binding is not None:
            if pname in tref.binding.defaulted:
                sites.append(f"{tref.source_rel}:{tref.line}(省略)")
            else:
                for n, expr in tref.binding.arguments:
                    if n == pname and _is_const_none(expr):
                        sites.append(f"{tref.source_rel}:{tref.line}(传None)")
    return sites


def _test_omitted_sites_for(engine: MustDataflowEngine, qual: str, pname: str) -> List[str]:
    sites: List[str] = []
    for tref in engine.test_refs_by_target.get(qual, ()):
        if tref.kind in (CALL, CONSTRUCTOR) and tref.binding is not None and tref.binding.decidable:
            if pname in tref.binding.defaulted:
                sites.append(f"{tref.source_rel}:{tref.line}")
    return sites


def extract_never_none_params(engine: MustDataflowEngine) -> List[Dict[str, Any]]:
    hits: List[Dict[str, Any]] = []
    ctx = engine.ctx
    program = engine.program

    for qual, fn in program.by_qual.items():
        if role_of(fn.rel) != PRODUCTION or fn.kind == LAMBDA:
            continue
        if qual in engine.func_open_reason or fn.signature is None:
            continue
        if not isinstance(fn.node, FUNCTION_NODES):
            continue

        none_params = [p for p, dft in fn.signature.defaults.items() if _is_const_none(dft)]
        if not none_params:
            continue

        family = engine.override_families.get(qual, frozenset({qual}))

        for pname in none_params:
            if not engine.param_complete.get((qual, pname), False):
                continue
            check_line = _fn_body_checks_param_none(fn.node, pname)
            if check_line is None:
                continue

            pf = engine.facts.get(("param", qual, pname), BOTTOM)
            if not pf.is_non_none():
                continue

            if len(family) > 1:
                family_ok = True
                for sib_qual in family:
                    if sib_qual == qual:
                        continue
                    sib_fn = program.by_qual.get(sib_qual)
                    if sib_fn is None or sib_fn.signature is None:
                        continue
                    sib_params = set(sib_fn.signature.positional) | set(sib_fn.signature.kwonly)
                    if pname not in sib_params:
                        continue
                    sib_calls = [r for r in engine.prod_refs_by_target.get(sib_qual, ()) if r.kind in (CALL, CONSTRUCTOR)]
                    if sib_calls:
                        sib_f = engine.facts.get(("param", sib_qual, pname), BOTTOM)
                        if not sib_f.is_non_none():
                            family_ok = False
                            break
                if not family_ok:
                    continue

            prod_calls = engine.param_prod_call_count.get((qual, pname), 0)
            test_none_sites = _test_none_sites_for(engine, qual, pname)
            test_only_dev = bool(test_none_sites)

            rel = fn.rel
            lines = ctx.lines_by_rel.get(rel, [])
            sym = qual.split("::", 1)[1]
            bucket = common.bucket_of(rel, ctx.changed)

            if test_only_dev:
                detail = (
                    f"形参 `{pname}=None` 在全部 {prod_calls} 处生产调用均跨过程实证为 NON_NONE（L{check_line} 判空死防御），"
                    f"唯独 {len(test_none_sites)} 处测试省略/传None（母题D+A）"
                )
            else:
                detail = (
                    f"形参 `{pname}=None` 在全部 {prod_calls} 处生产调用均跨过程实证为 NON_NONE，"
                    f"L{check_line} 判空为死防御"
                )
            hits.append({
                "rule": "v5_never_none_param",
                "motif": "D" if test_only_dev else "A",
                "tier": "high",
                "path": rel,
                "line": fn.node.lineno,
                "check_line": check_line,
                "symbol": sym,
                "param": pname,
                "bucket": bucket,
                "prod_calls": prod_calls,
                "override_family_size": len(family),
                "test_only_deviation": test_only_dev,
                "test_none_sites": test_none_sites[:5],
                "detail": detail,
                "snippet": common.snippet_at(lines, check_line),
            })
    return hits


def extract_never_omitted_defaults(
    engine: MustDataflowEngine,
    never_none_keys: Set[Tuple[str, str]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """NEW V5 Rule (`v5_never_omitted_default`, Motif A/D, extending `scan_constant_arguments`):
    Internal production functions/methods whose parameter has a default value (`=None` or literal),
    has >= 1 complete production call site, and is EXPLICITLY PASSED at 100% of production call sites
    (0 prod omissions; reports `test_omits` separately to distinguish Motif A vs Motif D).
    Replaces V4's noisy middle-relay chain bloat.
    """
    hits: List[Dict[str, Any]] = []
    ctx = engine.ctx
    program = engine.program
    stats_c: Counter = Counter()

    def _is_literal_or_none_default(node: ast.expr) -> bool:
        if isinstance(node, ast.Constant):
            return True
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)) and isinstance(node.operand, ast.Constant):
            return isinstance(node.operand.value, (int, float))
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)) and all(isinstance(e, ast.Constant) for e in node.elts):
            return True
        if isinstance(node, ast.Dict) and not node.keys:
            return True
        return False

    for qual, fn in program.by_qual.items():
        if role_of(fn.rel) != PRODUCTION or fn.kind == LAMBDA:
            continue
        if qual in engine.func_open_reason or fn.signature is None:
            continue
        if not isinstance(fn.node, FUNCTION_NODES):
            continue
        if not fn.signature.defaults:
            continue

        family = engine.override_families.get(qual, frozenset({qual}))

        for pname, dft_expr in fn.signature.defaults.items():
            if not _is_literal_or_none_default(dft_expr):
                continue
            if not engine.param_complete.get((qual, pname), False):
                continue
            prod_calls = engine.param_prod_call_count.get((qual, pname), 0)
            prod_omits = engine.param_prod_omitted_count.get((qual, pname), 0)
            if prod_calls < 1 or prod_omits != 0:
                continue

            # Override-family soundness: ensure no sibling in inheritance family omits `pname` in prod
            if len(family) > 1:
                sib_omits = False
                for sib_qual in family:
                    if sib_qual == qual:
                        continue
                    sib_fn = program.by_qual.get(sib_qual)
                    if sib_fn is None or sib_fn.signature is None:
                        continue
                    if pname not in (set(sib_fn.signature.positional) | set(sib_fn.signature.kwonly)):
                        continue
                    if sib_qual in engine.func_open_reason:
                        sib_omits = True
                        break
                    if engine.param_prod_omitted_count.get((sib_qual, pname), 0) > 0:
                        sib_omits = True
                        break
                if sib_omits:
                    stats_c["skipped_override_family_omitted"] += 1
                    continue

            test_omit_sites = _test_omitted_sites_for(engine, qual, pname)
            test_omits = len(test_omit_sites)
            motif = "D" if test_omits > 0 else "A"
            is_none_dft = _is_const_none(dft_expr)
            dft_str = _short_default_repr(dft_expr)
            rel = fn.rel
            lines = ctx.lines_by_rel.get(rel, [])
            sym = qual.split("::", 1)[1]
            bucket = common.bucket_of(rel, ctx.changed)

            stats_c["total"] += 1
            stats_c["test_omitted_only" if test_omits > 0 else "never_omitted_anywhere"] += 1
            if is_none_dft:
                stats_c["none_default"] += 1
            if fn.name == "__init__":
                stats_c["in_init"] += 1

            detail = (
                f"形参 `{pname}={dft_str}` 在全部 {prod_calls} 处生产调用均被显式传入（prod_omits=0"
                + (f"，仅 {test_omits} 处测试省略 -> 母题D" if test_omits > 0 else "，测试亦 0 省略 -> 母题A")
                + "）"
            )
            hits.append({
                "rule": "v5_never_omitted_default",
                "motif": motif,
                "tier": "high" if (test_omits > 0 or prod_calls >= 2) else "medium",
                "path": rel,
                "line": fn.node.lineno,
                "symbol": sym,
                "param": pname,
                "default_repr": dft_str,
                "is_none_default": is_none_dft,
                "bucket": bucket,
                "prod_calls": prod_calls,
                "prod_omits": 0,
                "test_omits": test_omits,
                "test_omit_sites": test_omit_sites[:5],
                "also_never_none_param": (qual, pname) in never_none_keys,
                "detail": detail,
                "snippet": common.snippet_at(lines, fn.node.lineno),
            })

    return hits, dict(stats_c)


_MOCK_NAME_TOKENS = ("mock", "magicmock", "simplenamespace", "dummy", "fake", "stub")


def _find_param_duck_guards(fn_node: ast.AST, pname: str) -> List[Tuple[int, str, Optional[str]]]:
    guards: List[Tuple[int, str, Optional[str]]] = []
    if not isinstance(fn_node, FUNCTION_NODES):
        return guards
    stack: List[ast.AST] = list(fn_node.body)
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            if n.func.id in ("getattr", "hasattr") and len(n.args) >= 2:
                if isinstance(n.args[0], ast.Name) and n.args[0].id == pname:
                    attr = _const_str(n.args[1])
                    if n.func.id == "hasattr" or len(n.args) >= 3:
                        guards.append((n.lineno, n.func.id, attr))
            elif n.func.id == "isinstance" and len(n.args) == 2:
                if isinstance(n.args[0], ast.Name) and n.args[0].id == pname:
                    guards.append((n.lineno, "isinstance", None))
        elif isinstance(n, ast.Try):
            catches_attr = False
            for h in n.handlers:
                if h.type is not None:
                    td = ast.dump(h.type)
                    if "AttributeError" in td or "TypeError" in td:
                        catches_attr = True
            if catches_attr:
                for sub in ast.walk(ast.Module(body=n.body, type_ignores=[])):
                    if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and sub.value.id == pname:
                        guards.append((n.lineno, "except_AttributeError_TypeError", sub.attr))
                        break
        stack.extend(ast.iter_child_nodes(n))
    return guards


def _class_has_attr(program: Program, cid: str, attr: str, prod_values: Dict[Tuple[Hashable, ...], Values]) -> bool:
    cls = program.classes.get(cid)
    if cls is None:
        return False
    if program.lookup(cid, attr) is not None:
        return True
    for owner in cls.mro:
        if field_key(owner, attr) in prod_values:
            return True
        ocls = program.classes.get(owner)
        if ocls is not None:
            for fname, _ in ocls.fields:
                if fname == attr:
                    return True
    return False


def _test_expr_looks_like_mock(expr: ast.AST, test_fn_node: Optional[ast.AST]) -> Optional[str]:
    def check_e(e: ast.AST) -> Optional[str]:
        if isinstance(e, ast.Call):
            ch = _attr_chain(e.func)
            low = ch.lower()
            if any(tok in low for tok in _MOCK_NAME_TOKENS):
                return ch or "Mock()"
        if isinstance(e, ast.Name):
            low = e.id.lower()
            if any(tok in low for tok in ("mock_", "fake_", "dummy_", "stub_")):
                return e.id
        return None

    direct = check_e(expr)
    if direct:
        return direct
    if isinstance(expr, ast.Name) and test_fn_node is not None:
        for n in ast.walk(test_fn_node):
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                if n.targets[0].id == expr.id:
                    hit = check_e(n.value)
                    if hit:
                        return f"{expr.id}={hit}"
    return None


def extract_static_mock_life_support(engine: MustDataflowEngine) -> List[Dict[str, Any]]:
    hits: List[Dict[str, Any]] = []
    ctx = engine.ctx
    program = engine.program

    for qual, fn in program.by_qual.items():
        if role_of(fn.rel) != PRODUCTION or fn.kind == LAMBDA or fn.signature is None:
            continue
        if not isinstance(fn.node, FUNCTION_NODES):
            continue
        if fn.name.startswith("__") and fn.name.endswith("__") and fn.name != "__init__":
            continue
        prod_calls = [r for r in engine.prod_refs_by_target.get(qual, ()) if r.kind in (CALL, CONSTRUCTOR)]
        if not prod_calls:
            continue
        test_calls = [r for r in engine.test_refs_by_target.get(qual, ()) if r.kind in (CALL, CONSTRUCTOR)]

        all_params = list(fn.signature.positional) + list(fn.signature.kwonly)
        if fn.owner is not None and fn.kind != STATIC and all_params:
            all_params = all_params[1:]

        for pname in all_params:
            guards = _find_param_duck_guards(fn.node, pname)
            if not guards:
                continue

            pvals = ctx.prod_values.get(param_key(qual, pname), EMPTY)
            prod_insts = sorted({
                v.cls for v in pvals
                if isinstance(v, Inst)
                and role_of(v.cls.split("::", 1)[0]) == PRODUCTION
                and "typing.Protocol" not in program.external_ancestry(v.cls)
            })
            prod_non_inst = [
                v for v in pvals
                if not isinstance(v, Inst)
                and not (isinstance(v, ExternalInst) and v.symbol == "builtins.object")
            ]
            pf = engine.facts.get(("param", qual, pname), BOTTOM)

            if not prod_insts or prod_non_inst:
                continue
            if qual in engine.func_open_reason and not engine.func_open_reason[qual].startswith("non_transparent"):
                if engine.func_open_reason[qual].startswith(("unresolved_compat", "escaped_or_hook")):
                    continue

            avals = ctx.all_values.get(param_key(qual, pname), EMPTY)
            test_only_vals = avals - pvals
            test_mock_types: List[str] = []
            for v in test_only_vals:
                if isinstance(v, Inst) and role_of(v.cls.split("::", 1)[0]) == TEST:
                    test_mock_types.append(f"TestClass:{v.cls.split('::', 1)[1]}")
                elif isinstance(v, ExternalInst):
                    low = v.symbol.lower()
                    if any(tok in low for tok in ("mock", "simplenamespace", "types.")):
                        test_mock_types.append(f"ExternalMock:{v.symbol}")

            test_mock_sites: List[str] = []
            for tref in test_calls:
                if tref.binding is None:
                    continue
                tfn = program.by_qual.get(tref.source_qual)
                tfn_node = tfn.node if tfn is not None else None
                for n, aexpr in tref.binding.arguments:
                    if n == pname:
                        m = _test_expr_looks_like_mock(aexpr, tfn_node)
                        if m:
                            test_mock_sites.append(f"{tref.source_rel}:{tref.line}({m})")

            if not test_mock_types and not test_mock_sites:
                continue

            for gline, gkind, gattr in guards:
                if gattr is not None:
                    attr_guaranteed = all(_class_has_attr(program, cid, gattr, ctx.prod_values) for cid in prod_insts)
                elif gkind == "isinstance":
                    attr_guaranteed = len(prod_insts) >= 1
                else:
                    attr_guaranteed = True
                if not attr_guaranteed:
                    continue

                rel = fn.rel
                lines = ctx.lines_by_rel.get(rel, [])
                sym = qual.split("::", 1)[1]
                bucket = common.bucket_of(rel, ctx.changed)
                prod_short = [c.split("::", 1)[1] for c in prod_insts]
                hits.append({
                    "rule": "v5_static_mock_life_support",
                    "motif": "D",
                    "tier": "high",
                    "path": rel,
                    "line": gline,
                    "symbol": sym,
                    "param": pname,
                    "bucket": bucket,
                    "guard_kind": gkind,
                    "guarded_attr": gattr,
                    "prod_types": prod_short,
                    "prod_non_none": pf.is_non_none(),
                    "test_mock_types": sorted(set(test_mock_types))[:5],
                    "test_mock_sites": test_mock_sites[:5],
                    "detail": (
                        f"静态 Mock 维生实证: 形参 `{pname}` 生产仅传入具体类 {prod_short}（均含 `{gattr or '目标类型'}`），"
                        f"仅测试传入 {sorted(set(test_mock_types))[:3] or test_mock_sites[:3]}，L{gline} 的 `{gkind}` 防御专供测试替身"
                    ),
                    "snippet": common.snippet_at(lines, gline),
                })
                break
    return hits


READONLY_BUILTINS = frozenset({
    "len", "sorted", "bool", "tuple", "frozenset", "set", "json.dumps",
    "any", "all", "sum", "min", "max", "enumerate", "zip", "reversed", "str", "repr",
})


def extract_unmutated_copies(engine: MustDataflowEngine) -> List[Dict[str, Any]]:
    hits: List[Dict[str, Any]] = []
    ctx = engine.ctx
    program = engine.program

    for qual, fn in program.by_qual.items():
        if role_of(fn.rel) != PRODUCTION or fn.kind == LAMBDA:
            continue
        if not isinstance(fn.node, FUNCTION_NODES):
            continue
        rel = fn.rel
        lines = ctx.lines_by_rel.get(rel, [])
        sym = qual.split("::", 1)[1]
        bucket = common.bucket_of(rel, ctx.changed)
        is_repo = rel.startswith("data/repositories/")

        fn_nodes = _walk_fn_body(fn.node)
        copy_vars: Dict[str, Tuple[int, str, str]] = {}
        assign_counts: Counter = Counter()
        for n in fn_nodes:
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                assign_counts[n.targets[0].id] += 1

        for n in fn_nodes:
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                v = n.targets[0].id
                if assign_counts[v] != 1:
                    continue
                val = n.value
                copy_kind = ""
                src_chain = ""
                if isinstance(val, ast.Call):
                    c = _attr_chain(val.func)
                    if c in ("dict", "list", "copy.copy", "copy.deepcopy", "deepcopy") and len(val.args) == 1 and not val.keywords:
                        arg0 = val.args[0]
                        if c == "dict":
                            if is_repo or isinstance(arg0, ast.Call):
                                continue
                            if isinstance(arg0, ast.Name):
                                pvals = ctx.prod_values.get(param_key(qual, arg0.id), EMPTY) | ctx.prod_values.get(local_key(qual, arg0.id), EMPTY)
                                if not any(isinstance(pv, MapT) or (isinstance(pv, Site) and pv.kind == "dict") for pv in pvals):
                                    continue
                            elif not isinstance(arg0, ast.Attribute):
                                continue
                        if c == "list":
                            if not isinstance(arg0, ast.Attribute):
                                if isinstance(arg0, ast.Name):
                                    pvals = ctx.prod_values.get(param_key(qual, arg0.id), EMPTY) | ctx.prod_values.get(local_key(qual, arg0.id), EMPTY)
                                    if not any(isinstance(pv, Site) and pv.kind == "list" for pv in pvals):
                                        continue
                                else:
                                    continue
                        copy_kind = f"{c}(...)"
                        src_chain = _attr_chain(arg0)
                    elif isinstance(val.func, ast.Attribute) and val.func.attr == "copy" and not val.args and not val.keywords:
                        copy_kind = ".copy()"
                        src_chain = _attr_chain(val.func.value)
                elif isinstance(val, ast.Subscript) and isinstance(val.slice, ast.Slice):
                    if val.slice.lower is None and val.slice.upper is None and val.slice.step is None:
                        copy_kind = "[:]"
                        src_chain = _attr_chain(val.value)
                if copy_kind:
                    copy_vars[v] = (n.lineno, copy_kind, src_chain)

        if not copy_vars:
            continue

        mutated: Set[str] = set()
        escaped: Set[str] = set()
        mutated_sources: Set[str] = set()

        for n in fn_nodes:
            if isinstance(n, (ast.Assign, ast.AugAssign)):
                targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                for t in targets:
                    if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name):
                        mutated.add(t.value.id)
                        mutated_sources.add(_attr_chain(t.value))
                    elif isinstance(t, ast.Attribute):
                        if isinstance(n, ast.Assign):
                            for sub in ast.walk(n.value):
                                if isinstance(sub, ast.Name) and sub.id in copy_vars:
                                    escaped.add(sub.id)
                        mutated_sources.add(_attr_chain(t))
                    elif isinstance(t, ast.Subscript):
                        if isinstance(n, ast.Assign):
                            for sub in ast.walk(n.value):
                                if isinstance(sub, ast.Name) and sub.id in copy_vars:
                                    escaped.add(sub.id)
                        mutated_sources.add(_attr_chain(t.value))
            elif isinstance(n, ast.Delete):
                for t in n.targets:
                    if isinstance(t, ast.Subscript):
                        if isinstance(t.value, ast.Name):
                            mutated.add(t.value.id)
                        mutated_sources.add(_attr_chain(t.value))
            elif isinstance(n, ast.Call):
                if isinstance(n.func, ast.Attribute):
                    if isinstance(n.func.value, ast.Name) and n.func.attr in MUTATING_METHODS:
                        mutated.add(n.func.value.id)
                    if n.func.attr in MUTATING_METHODS or n.func.attr.startswith(("remove", "add", "delete", "close", "clear", "set")):
                        owner_ch = _attr_chain(n.func.value)
                        if owner_ch:
                            mutated_sources.add(owner_ch)
                c = _attr_chain(n.func)
                if c not in READONLY_BUILTINS:
                    for a in n.args:
                        if isinstance(a, ast.Name) and a.id in copy_vars:
                            escaped.add(a.id)
                    for kw in n.keywords:
                        if isinstance(kw.value, ast.Name) and kw.value.id in copy_vars:
                            escaped.add(kw.value.id)
            elif isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) and n.value is not None:
                for sub in ast.walk(n.value):
                    if isinstance(sub, ast.Name) and sub.id in copy_vars:
                        escaped.add(sub.id)
            elif isinstance(n, (ast.Dict, ast.List, ast.Tuple, ast.Set)):
                for sub in ast.walk(n):
                    if isinstance(sub, ast.Name) and sub.id in copy_vars:
                        escaped.add(sub.id)

        for v, (ln, ckind, src_ch) in copy_vars.items():
            if v in mutated or v in escaped:
                continue
            if src_ch:
                src_owner = src_ch.rsplit(".", 1)[0] if "." in src_ch else ""
                if src_ch in mutated_sources or (src_owner and src_owner in mutated_sources):
                    continue
            hits.append({
                "rule": "v5_unmutated_copy_in_scope",
                "motif": "M",
                "tier": "medium",
                "path": rel,
                "line": ln,
                "symbol": sym,
                "bucket": bucket,
                "var": v,
                "copy_kind": ckind,
                "detail": f"突变逃逸实证: `{v} = {ckind}` 在作用域内 0 次原地改写、未逃逸且源对象未修改，属无用拷贝",
                "snippet": common.snippet_at(lines, ln),
            })
    return hits


# ---------------------------------------------------------------------------
# 7. Call-Graph & SQL Fact Extraction (Shared by MayThrow, Tx Reread, N+1, Motif L)
# ---------------------------------------------------------------------------

def _eval_static_str(node: ast.AST, mod_consts: Dict[str, str], depth: int = 0) -> Optional[str]:
    if depth > 6:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: List[str] = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            elif isinstance(v, ast.FormattedValue):
                inner = _eval_static_str(v.value, mod_consts, depth + 1)
                parts.append(inner if inner is not None else "{?}")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_static_str(node.left, mod_consts, depth + 1)
        right = _eval_static_str(node.right, mod_consts, depth + 1)
        if left is not None or right is not None:
            return (left or "{?}") + (right or "{?}")
        return None
    if isinstance(node, ast.Name):
        return mod_consts.get(node.id)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "join" and isinstance(node.func.value, ast.Constant) and isinstance(node.func.value.value, str):
            sep = node.func.value.value
            if node.args and isinstance(node.args[0], (ast.List, ast.Tuple)):
                pieces: List[str] = []
                for elt in node.args[0].elts:
                    s = _eval_static_str(elt, mod_consts, depth + 1)
                    pieces.append(s if s is not None else "{?}")
                return sep.join(pieces)
        if node.func.attr == "format":
            base = _eval_static_str(node.func.value, mod_consts, depth + 1)
            if base is not None:
                return base
    return None


DDL_PREFIX_RE = re.compile(
    r"^\s*(?:--[^\n]*\n\s*)*(?:CREATE|DROP|ALTER|PRAGMA|VACUUM|ANALYZE|ATTACH|DETACH|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|EXPLAIN)\b",
    re.IGNORECASE,
)
DDL_HEAD_RE = re.compile(
    r"\bCREATE\s+(?:TEMP\s+|TEMPORARY\s+)?(?:TABLE|TRIGGER|VIEW|INDEX|UNIQUE\s+INDEX)\b",
    re.IGNORECASE,
)
TRIGGER_RAISE_RE = re.compile(r"\bSELECT\s+RAISE\s*\(", re.IGNORECASE)
AGG_RE = re.compile(r"\b(?:COUNT|SUM|MAX|MIN|AVG|GROUP_CONCAT|TOTAL)\s*\(", re.IGNORECASE)
LEADING_SQL_COMMENTS_RE = re.compile(r"^(?:\s*--[^\n]*\n|\s*/\*.*?\*/|\s+)+", re.DOTALL)


def _is_ddl_sql(txt: str) -> bool:
    if DDL_PREFIX_RE.search(txt):
        return True
    if DDL_HEAD_RE.search(txt[:80]):
        return True
    if TRIGGER_RAISE_RE.search(txt):
        return True
    return False


@dataclass(frozen=True)
class DirectSqlOp:
    op: str  # "READ" | "WRITE"
    write_kind: str  # "INSERT" | "UPDATE" | "DELETE" | "REPLACE" | ""
    table: str
    is_batch: bool
    is_executemany: bool
    sql_snippet: str
    key_cols: Tuple[str, ...]
    read_cols: Tuple[str, ...]
    joined_tables: Tuple[str, ...]
    has_aggregate: bool
    line: int
    dom_conds: Tuple[Tuple[Any, ...], ...] = ()
    in_memo_guard: Optional[str] = None
    node_id: int = 0
    exec_call_id: int = 0


def _parse_sql_ops_from_text(
    txt: str,
    known_tables: Set[str],
    singleton_tables: Set[str],
    line: int,
    dom_conds: Tuple[Tuple[Any, ...], ...],
    *,
    is_executemany: bool = False,
) -> List[DirectSqlOp]:
    """V5 CRITICAL FIX: Classify top-level SQL verb cleanly!
    - Top-level DML (`INSERT`/`REPLACE`/`UPDATE`/`DELETE`) emits ONLY a `WRITE` op.
      NEVER emits a spurious `READ` op for `WHERE col IN (SELECT ...)` subqueries inside DML!
    - Top-level `SELECT` / `WITH ... SELECT` emits `READ` ops.
    """
    if not txt or len(txt) < 10:
        return []
    if _is_ddl_sql(txt):
        return []

    stripped = LEADING_SQL_COMMENTS_RE.sub("", txt).lstrip()
    up = stripped.upper()
    snip = " ".join(txt.strip().split())[:160]

    # Check top-level DML verb first
    w_head_m = re.match(
        r"^(INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)\s+\"?([A-Za-z_][A-Za-z0-9_]*)\"?",
        stripped,
        re.IGNORECASE,
    )
    if w_head_m:
        head = w_head_m.group(1).upper()
        tbl = w_head_m.group(2)
        if tbl not in known_tables or tbl in singleton_tables:
            return []
        if head.startswith("INSERT"):
            wkind = "INSERT"
        elif head.startswith("REPLACE"):
            wkind = "REPLACE"
        elif head.startswith("UPDATE"):
            wkind = "UPDATE"
        else:
            wkind = "DELETE"
        is_batch_dml = bool(
            is_executemany
            or "JSON_EACH" in up
            or re.search(r"\bIN\s*\(\s*\?", up)
            or "{placeholders}" in txt.lower()
        )
        key_cols: List[str] = []
        if wkind in ("INSERT", "REPLACE"):
            cm = re.search(r"\bINTO\s+\"?" + re.escape(tbl) + r"\"?\s*\(([^)]+)\)", stripped, re.IGNORECASE)
            if cm:
                key_cols = [c.strip().strip('"').strip("'") for c in cm.group(1).split(",") if c.strip()]
        elif wkind == "UPDATE":
            sm = re.search(r"\bSET\s+(.*?)(?:\bWHERE\b|$)", stripped, re.IGNORECASE | re.DOTALL)
            if sm:
                key_cols.extend(re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=", sm.group(1)))
            wm = re.search(r"\bWHERE\s+(.*)", stripped, re.IGNORECASE | re.DOTALL)
            if wm:
                key_cols.extend(re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*(?:=|IN\b)", wm.group(1), re.IGNORECASE))
        else:
            wm = re.search(r"\bWHERE\s+(.*)", stripped, re.IGNORECASE | re.DOTALL)
            if wm:
                key_cols.extend(re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*(?:=|IN\b)", wm.group(1), re.IGNORECASE))
        return [DirectSqlOp(
            op="WRITE",
            write_kind=wkind,
            table=tbl,
            is_batch=is_batch_dml,
            is_executemany=is_executemany,
            sql_snippet=snip,
            key_cols=tuple(dict.fromkeys(key_cols))[:12],
            read_cols=(),
            joined_tables=(),
            has_aggregate=False,
            line=line,
            dom_conds=dom_conds,
        )]

    # Top-level SELECT or CTE SELECT
    if not (up.startswith("SELECT ") or up.startswith("SELECT\n") or up.startswith("SELECT\t") or up.startswith("WITH ")):
        return []
    # Exclude WITH ... INSERT/UPDATE/DELETE CTEs from READ
    if up.startswith("WITH ") and re.search(r"\)\s*(?:INSERT|UPDATE|DELETE|REPLACE)\b", up):
        return []

    is_batch = bool(
        "JSON_EACH" in up
        or re.search(r"\bIN\s*\(", up)
        or "{placeholders}" in txt.lower()
    )
    proj_m = re.search(r"\bSELECT\s+(?:DISTINCT\s+)?(.*?)\bFROM\b", stripped, re.IGNORECASE | re.DOTALL)
    proj_txt = proj_m.group(1) if proj_m else ""
    has_agg = bool(AGG_RE.search(proj_txt) or re.search(r"\bGROUP\s+BY\b", up))
    raw_cols: List[str] = []
    if proj_txt:
        for part in proj_txt.split(","):
            p = part.strip()
            if not p:
                continue
            p_clean = re.split(r"\s+AS\s+", p, flags=re.IGNORECASE)[0].strip()
            raw_cols.append(p_clean[:40])
    where_m = re.search(r"\bWHERE\s+(.*?)(?:\bORDER\s+BY\b|\bGROUP\s+BY\b|\bLIMIT\b|$)", stripped, re.IGNORECASE | re.DOTALL)
    wcols: List[str] = []
    if where_m:
        wcols = re.findall(r"(?:[A-Za-z_][A-Za-z0-9_]*\.)?([A-Za-z_][A-Za-z0-9_]*)\s*(?:=|IN\b|IS\b)", where_m.group(1), re.IGNORECASE)

    from_tables: List[str] = []
    join_tables: List[str] = []
    for m in re.finditer(r"\b(FROM|JOIN)\s+\"?([A-Za-z_][A-Za-z0-9_]*)\"?", stripped, re.IGNORECASE):
        kw, tbl = m.group(1).upper(), m.group(2)
        if tbl in known_tables and tbl not in singleton_tables:
            if kw == "FROM":
                from_tables.append(tbl)
            else:
                join_tables.append(tbl)
    all_read_tables = list(dict.fromkeys(from_tables + join_tables))
    ops: List[DirectSqlOp] = []
    for tbl in all_read_tables:
        other_joins = tuple(t for t in join_tables if t != tbl)
        if tbl in join_tables and from_tables:
            other_joins = tuple(dict.fromkeys([*from_tables, *[t for t in join_tables if t != tbl]]))
        ops.append(DirectSqlOp(
            op="READ",
            write_kind="",
            table=tbl,
            is_batch=is_batch,
            is_executemany=False,
            sql_snippet=snip,
            key_cols=tuple(dict.fromkeys(wcols))[:10],
            read_cols=tuple(raw_cols[:12]),
            joined_tables=other_joins,
            has_aggregate=has_agg,
            line=line,
            dom_conds=dom_conds,
        ))
    return ops


def _extract_test_preds(test: ast.expr, positive: bool) -> List[Tuple[Any, ...]]:
    preds: List[Tuple[Any, ...]] = []
    if positive and isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        for v in test.values:
            preds.extend(_extract_test_preds(v, True))
        return preds
    if (not positive) and isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
        for v in test.values:
            preds.extend(_extract_test_preds(v, False))
        return preds
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _extract_test_preds(test.operand, not positive)
    if isinstance(test, ast.Name):
        preds.append(("truthy" if positive else "falsy", test.id))
        return preds
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
        left, op, right = test.left, test.ops[0], test.comparators[0]
        if isinstance(left, ast.Name) and isinstance(right, ast.Constant):
            val = right.value
            if val is None:
                if isinstance(op, ast.Is):
                    preds.append(("is_none" if positive else "not_none", left.id))
                elif isinstance(op, ast.IsNot):
                    preds.append(("not_none" if positive else "is_none", left.id))
            elif isinstance(op, ast.Eq):
                preds.append(("eq" if positive else "neq", left.id, val))
            elif isinstance(op, ast.NotEq):
                preds.append(("neq" if positive else "eq", left.id, val))
            elif isinstance(op, ast.Is) and isinstance(val, bool):
                preds.append(("eq" if positive else "neq", left.id, val))
            elif isinstance(op, ast.IsNot) and isinstance(val, bool):
                preds.append(("neq" if positive else "eq", left.id, val))
    return preds


def _block_always_exits(stmts: Sequence[ast.stmt]) -> bool:
    if not stmts:
        return False
    last = stmts[-1]
    if isinstance(last, (ast.Return, ast.Raise, ast.Continue, ast.Break)):
        return True
    if isinstance(last, ast.Expr) and isinstance(last.value, ast.Call):
        tail = _attr_chain(last.value.func).split(".")[-1]
        if tail in ("reject", "abort"):
            return True
    return False


def _pred_is_false(pred: Tuple[Any, ...], env: Dict[str, Tuple[str, Any]]) -> bool:
    kind, var = pred[0], pred[1]
    if var not in env:
        return False
    tag, val = env[var]
    if tag != "const":
        return False
    if kind == "not_none":
        return val is None
    if kind == "is_none":
        return val is not None
    if kind == "truthy":
        return not bool(val)
    if kind == "falsy":
        return bool(val)
    if kind == "eq":
        return val != pred[2]
    if kind == "neq":
        return val == pred[2]
    return False


def _conds_feasible(conds: Sequence[Tuple[Any, ...]], env: Dict[str, Tuple[str, Any]]) -> Optional[Tuple[Any, ...]]:
    for c in conds:
        if _pred_is_false(c, env):
            return c
    return None


@dataclass
class CallEdgeSite:
    src_qual: str
    dst_qual: str
    certainty: str  # "definite" | "may"
    line: int
    span: Tuple[int, int, int, int]
    kind: str  # "call" | "property"
    dom_conds: Tuple[Tuple[Any, ...], ...]
    arg_map: Dict[str, Tuple[str, Any]]
    call_node: ast.AST
    in_memo_kind: Optional[str] = None
    memo_key_vars: Tuple[str, ...] = ()


def _const_of_expr(expr: ast.expr) -> Optional[Tuple[str, Any]]:
    if isinstance(expr, ast.Constant):
        if expr.value is None or isinstance(expr.value, (bool, int, str)):
            return ("const", expr.value)
    return None


def _build_arg_map(
    src_params: Set[str],
    dst_sig: Optional[Signature],
    binding: Optional[Binding],
    call_node: ast.AST,
) -> Dict[str, Tuple[str, Any]]:
    if dst_sig is None:
        return {}
    res: Dict[str, Tuple[str, Any]] = {}
    if binding is not None:
        seen_params: Dict[str, List[ast.expr]] = defaultdict(list)
        for pname, expr in binding.arguments:
            seen_params[pname].append(expr)
        for pname, exprs in seen_params.items():
            if len(exprs) == 1:
                expr = exprs[0]
                c = _const_of_expr(expr)
                if c is not None:
                    res[pname] = c
                elif isinstance(expr, ast.Name) and expr.id in src_params:
                    res[pname] = ("param", expr.id)
                else:
                    res[pname] = ("unknown", None)
            else:
                res[pname] = ("unknown", None)
        has_varkw = isinstance(call_node, ast.Call) and any(kw.arg is None for kw in call_node.keywords)
        if binding.decidable and not has_varkw:
            for pname in binding.defaulted:
                if pname not in res and pname in dst_sig.defaults:
                    c = _const_of_expr(dst_sig.defaults[pname])
                    if c is not None:
                        res[pname] = c
    elif isinstance(call_node, ast.Call):
        has_varkw = any(kw.arg is None for kw in call_node.keywords)
        for kw in call_node.keywords:
            if kw.arg:
                c = _const_of_expr(kw.value)
                if c is not None:
                    res[kw.arg] = c
                elif isinstance(kw.value, ast.Name) and kw.value.id in src_params:
                    res[kw.arg] = ("param", kw.value.id)
        if not has_varkw:
            for pname, dexpr in dst_sig.defaults.items():
                if pname in dst_sig.kwonly and pname not in res:
                    c = _const_of_expr(dexpr)
                    if c is not None:
                        res[pname] = c
    return res


def _analyze_fn_memo_or_preload_guards(fn: ast.AST, src_params: Set[str]) -> Dict[int, Tuple[str, Set[str]]]:
    line_guard: Dict[int, Tuple[str, Set[str]]] = {}
    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return line_guard

    local_deps: Dict[str, Set[str]] = {p: {p} for p in src_params}
    for node in _walk_fn_body(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            deps: Set[str] = set()
            for nm in _names_in(node.value):
                deps |= local_deps.get(nm, set())
            local_deps[node.targets[0].id] = deps

    def _param_deps(expr: ast.AST) -> Set[str]:
        out: Set[str] = set()
        for nm in _names_in(expr):
            if nm not in ("self", "cls"):
                out |= local_deps.get(nm, set())
        return out

    def _is_cache_store_target(stmt: ast.AST) -> bool:
        for sub in _walk_stmt_no_nested(stmt):
            if isinstance(sub, ast.Assign):
                for t in sub.targets:
                    if isinstance(t, (ast.Subscript, ast.Attribute)):
                        return True
            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                if sub.func.attr in ("update", "setdefault", "add"):
                    return True
        return False

    def _mark_nodes(stmts: Sequence[ast.stmt], kind: str, kvars: Set[str]) -> None:
        for st in stmts:
            for sub in _walk_stmt_no_nested(st):
                ln = getattr(sub, "lineno", 0)
                if ln:
                    prev = line_guard.get(ln)
                    if prev is None or (prev[0] == "preload" and kind == "memo_guard"):
                        line_guard[ln] = (kind, set(kvars))

    def _inspect_block(stmts: Sequence[ast.stmt]) -> None:
        for idx, stmt in enumerate(stmts):
            if isinstance(stmt, ast.If):
                test = stmt.test
                if _block_always_exits(stmt.body) and not stmt.orelse:
                    hit_key_vars: Optional[Set[str]] = None
                    if isinstance(test, ast.Compare) and len(test.ops) == 1:
                        op = test.ops[0]
                        if isinstance(op, ast.In):
                            hit_key_vars = _param_deps(test.left)
                        elif isinstance(op, ast.IsNot) and _is_const_none(test.comparators[0]):
                            hit_key_vars = _param_deps(test.left)
                    elif isinstance(test, ast.Name) and any(k in test.id.lower() for k in ("cached", "found", "existing", "hit", "loaded")):
                        hit_key_vars = _param_deps(test)
                    if hit_key_vars is not None and any(_is_cache_store_target(s) for s in stmts[idx + 1:]):
                        _mark_nodes(stmts[idx + 1:], "memo_guard", hit_key_vars)

                if _is_cache_store_target(ast.Module(body=list(stmt.body), type_ignores=[])):
                    miss_kvars: Optional[Set[str]] = None
                    if isinstance(test, ast.Compare) and len(test.ops) == 1:
                        op = test.ops[0]
                        if isinstance(op, ast.NotIn):
                            miss_kvars = _param_deps(test.left)
                        elif isinstance(op, ast.Is) and _is_const_none(test.comparators[0]):
                            if isinstance(test.left, ast.Call) and isinstance(test.left.func, ast.Attribute) and test.left.func.attr == "get":
                                miss_kvars = set()
                                for a in test.left.args:
                                    miss_kvars |= _param_deps(a)
                            elif isinstance(test.left, (ast.Attribute, ast.Name)):
                                assigns_self_attr = any(
                                    isinstance(sub, ast.Assign) and any(isinstance(t, ast.Attribute) for t in sub.targets)
                                    for s in stmt.body for sub in _walk_stmt_no_nested(s)
                                )
                                if not stmt.orelse and assigns_self_attr:
                                    miss_kvars = _param_deps(test.left)
                    elif isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
                        if isinstance(test.operand, ast.Attribute):
                            miss_kvars = set()
                        elif isinstance(test.operand, ast.Name) and any(k in test.operand.id.lower() for k in ("cached", "loaded", "ready")):
                            miss_kvars = set()
                    if miss_kvars is not None:
                        _mark_nodes(stmt.body, "memo_guard", miss_kvars)

                if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Is):
                    if _is_const_none(test.comparators[0]):
                        lhs_name = test.left.id if isinstance(test.left, ast.Name) else _attr_chain(test.left)
                        if any(tok in lhs_name.lower() for tok in ("fact", "state", "snapshot", "preload", "cache", "scope", "loaded", "context", "plan")):
                            _mark_nodes(stmt.body, "preload", set())
                elif isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
                    for v in test.values:
                        if isinstance(v, ast.Compare) and len(v.ops) == 1 and isinstance(v.ops[0], ast.Is):
                            if _is_const_none(v.comparators[0]):
                                lhs_name = v.left.id if isinstance(v.left, ast.Name) else _attr_chain(v.left)
                                if any(tok in lhs_name.lower() for tok in ("fact", "state", "snapshot", "preload", "cache", "scope", "loaded")):
                                    _mark_nodes(stmt.body, "preload", set())

                _inspect_block(stmt.body)
                _inspect_block(stmt.orelse)
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While, ast.With)):
                _inspect_block(stmt.body)
                if hasattr(stmt, "orelse"):
                    _inspect_block(stmt.orelse)
            elif isinstance(stmt, ast.Try):
                _inspect_block(stmt.body)
                for h in stmt.handlers:
                    _inspect_block(h.body)
                _inspect_block(stmt.orelse)
                _inspect_block(stmt.finalbody)

    _inspect_block(fn.body)
    return line_guard


def _collect_module_consts_and_enums(
    trees: Dict[str, Tuple[ast.Module, List[str]]],
) -> Tuple[Dict[str, Dict[str, str]], Dict[str, Dict[str, int]], Dict[str, Set[str]], Set[str]]:
    mod_str_consts: Dict[str, Dict[str, str]] = defaultdict(dict)
    mod_small_consts: Dict[str, Dict[str, int]] = defaultdict(dict)
    enum_classes_by_rel: Dict[str, Set[str]] = defaultdict(set)
    all_enum_names: Set[str] = set()

    for rel, (tree, _lines) in trees.items():
        local_strs: Dict[str, str] = {}
        for st in tree.body:
            if isinstance(st, ast.ClassDef):
                for b in st.bases:
                    bname = _attr_chain(b).split(".")[-1]
                    if bname in ("Enum", "IntEnum", "StrEnum", "Flag", "IntFlag"):
                        enum_classes_by_rel[rel].add(st.name)
                        all_enum_names.add(st.name)
            elif isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                nm = st.targets[0].id
                sval = _eval_static_str(st.value, local_strs)
                if sval is not None and len(sval) >= 10:
                    local_strs[nm] = sval
                    mod_str_consts[rel][nm] = sval
                val = st.value
                if isinstance(val, ast.Call) and isinstance(val.func, ast.Name) and val.func.id in ("frozenset", "set", "tuple", "list") and len(val.args) == 1:
                    val = val.args[0]
                if isinstance(val, (ast.Tuple, ast.List, ast.Set, ast.Dict)):
                    elts = val.keys if isinstance(val, ast.Dict) else val.elts
                    if all(isinstance(e, ast.Constant) for e in elts if e is not None):
                        if nm.isupper() or len(elts) <= 12:
                            mod_small_consts[rel][nm] = len(elts)
                elif isinstance(val, ast.Constant) and isinstance(val.value, int) and val.value <= 5:
                    mod_small_consts[rel][nm] = val.value
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
                nm = st.target.id
                sval = _eval_static_str(st.value, local_strs)
                if sval is not None and len(sval) >= 10:
                    local_strs[nm] = sval
                    mod_str_consts[rel][nm] = sval

    mod_by_dotted: Dict[str, str] = {}
    for rel in trees:
        dotted = rel[:-3].replace("/", ".")
        if dotted.endswith(".__init__"):
            dotted = dotted[:-9]
        mod_by_dotted[dotted] = rel

    for rel, (tree, _lines) in trees.items():
        pkg_parts = rel[:-3].split("/")[:-1]
        for st in tree.body:
            if isinstance(st, ast.ImportFrom):
                target_mod = ""
                if st.level and st.level > 0:
                    base = pkg_parts[: max(0, len(pkg_parts) - (st.level - 1))]
                    if st.module:
                        base = base + st.module.split(".")
                    target_mod = ".".join(base)
                elif st.module:
                    target_mod = st.module
                src_rel = mod_by_dotted.get(target_mod)
                if not src_rel:
                    continue
                for alias in st.names:
                    as_name = alias.asname or alias.name
                    if alias.name in mod_str_consts.get(src_rel, {}):
                        mod_str_consts[rel][as_name] = mod_str_consts[src_rel][alias.name]
                    if alias.name in mod_small_consts.get(src_rel, {}):
                        mod_small_consts[rel][as_name] = mod_small_consts[src_rel][alias.name]
                    if alias.name in enum_classes_by_rel.get(src_rel, set()):
                        enum_classes_by_rel[rel].add(as_name)

    return mod_str_consts, mod_small_consts, enum_classes_by_rel, all_enum_names


def _collect_fn_facts(
    qual: str,
    fn: ast.AST,
    rel: str,
    mod_consts: Dict[str, str],
    known_tables: Set[str],
    singleton_tables: Set[str],
    callsite_refs: Dict[Tuple[str, Tuple[int, int, int, int]], List[Tuple[str, Reference]]],
    callsite_line_refs: Dict[Tuple[str, int, int], List[Tuple[str, Reference]]],
    unresolved_sites: Set[Tuple[str, int, int, str]],
    method_name_to_quals: Dict[str, List[str]],
    func_asts: Dict[str, Tuple[ast.AST, str, List[str]]],
    index_funcs: Dict[str, Any],
) -> Tuple[List[DirectSqlOp], List[CallEdgeSite]]:
    src_params = _fn_param_names(fn)
    memo_guards = _analyze_fn_memo_or_preload_guards(fn, src_params)
    direct_sqls: List[DirectSqlOp] = []
    edges: List[CallEdgeSite] = []
    local_strs: Dict[str, str] = {}
    seen_sql_lines: Set[Tuple[int, str, str, bool]] = set()

    def _resolve_call_targets(call: ast.Call) -> List[Tuple[str, str, Optional[Binding]]]:
        span = _node_span(call)
        matched = callsite_refs.get((qual, span))
        if not matched:
            matched = callsite_line_refs.get((qual, call.lineno, call.col_offset))
        prod_matches = [(t, r) for t, r in (matched or []) if t in func_asts and r.kind in (CALL, CONSTRUCTOR)]
        if len(prod_matches) == 1:
            t, r = prod_matches[0]
            return [(t, "definite", r.binding)]
        if len(prod_matches) > 1:
            by_t: Dict[str, Optional[Binding]] = {}
            for t, r in prod_matches:
                by_t.setdefault(t, r.binding)
            return [(t, "may", b) for t, b in by_t.items()]
        if isinstance(call.func, ast.Attribute):
            attr = call.func.attr
            if attr not in IGNORED_GENERIC_METHODS:
                if (rel, call.func.lineno, call.func.col_offset, attr) in unresolved_sites or (
                    rel, call.lineno, call.col_offset, attr
                ) in unresolved_sites:
                    cands = [q for q in method_name_to_quals.get(attr, ()) if q != qual]
                    if 1 <= len(cands) <= 6:
                        return [(c, "may", None) for c in cands]
        return []

    def _resolve_prop_targets(attr_node: ast.Attribute) -> List[Tuple[str, str]]:
        span = _node_span(attr_node)
        matched = callsite_refs.get((qual, span))
        if not matched:
            matched = callsite_line_refs.get((qual, attr_node.lineno, attr_node.col_offset))
        prod_matches = [(t, r) for t, r in (matched or []) if t in func_asts and r.kind == PROPERTY]
        if len(prod_matches) == 1:
            return [(prod_matches[0][0], "definite")]
        if len(prod_matches) > 1:
            return [(t, "may") for t in dict.fromkeys(t for t, _ in prod_matches)]
        return []

    is_schema_def_file = rel.endswith("_schema.py") or rel == "core/infrastructure/schema_registry.py"
    fn_executes_sql = False
    if is_schema_def_file:
        for _n in _walk_fn_body(fn):
            if isinstance(_n, ast.Call) and isinstance(_n.func, ast.Attribute):
                if _n.func.attr in ("execute", "executemany", "fetchone", "fetchall", "fetchmany"):
                    fn_executes_sql = True
                    break

    def _record_sql_from_expr(
        expr: ast.AST, line: int, dom: Tuple[Tuple[Any, ...], ...],
        *, is_executemany: bool = False, exec_call_id: int = 0
    ) -> None:
        if is_schema_def_file and not fn_executes_sql:
            return
        env_strs = {**mod_consts, **local_strs}
        txt = _eval_static_str(expr, env_strs)
        if not txt or len(txt) < 10:
            return
        parsed = _parse_sql_ops_from_text(txt, known_tables, singleton_tables, line, dom, is_executemany=is_executemany)
        for op in parsed:
            k = (op.line, op.op, op.table, op.is_executemany)
            if k not in seen_sql_lines:
                seen_sql_lines.add(k)
                mg = memo_guards.get(line)
                guard_tag = None
                if mg is not None:
                    guard_tag = "preload" if mg[0] == "preload" else ("invariant" if not mg[1] else "per_key")
                direct_sqls.append(DirectSqlOp(
                    op=op.op, write_kind=op.write_kind, table=op.table,
                    is_batch=op.is_batch, is_executemany=op.is_executemany,
                    sql_snippet=op.sql_snippet, key_cols=op.key_cols, read_cols=op.read_cols,
                    joined_tables=op.joined_tables, has_aggregate=op.has_aggregate,
                    line=op.line, dom_conds=op.dom_conds, in_memo_guard=guard_tag,
                    node_id=id(expr), exec_call_id=exec_call_id,
                ))

    def _walk_expr(expr: ast.AST, dom: Tuple[Tuple[Any, ...], ...]) -> None:
        if isinstance(expr, ast.IfExp):
            _walk_expr(expr.test, dom)
            _walk_expr(expr.body, dom + tuple(_extract_test_preds(expr.test, True)))
            _walk_expr(expr.orelse, dom + tuple(_extract_test_preds(expr.test, False)))
            return
        if isinstance(expr, ast.Lambda):
            return
        if isinstance(expr, ast.Call):
            _walk_expr(expr.func, dom)
            is_exec_many = isinstance(expr.func, ast.Attribute) and expr.func.attr == "executemany"
            for a in expr.args:
                if isinstance(a, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Name, ast.Call)):
                    _record_sql_from_expr(a, expr.lineno, dom, is_executemany=is_exec_many, exec_call_id=id(expr))
                _walk_expr(a, dom)
            for kw in expr.keywords:
                if isinstance(kw.value, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Name, ast.Call)):
                    _record_sql_from_expr(kw.value, expr.lineno, dom, is_executemany=is_exec_many, exec_call_id=id(expr))
                _walk_expr(kw.value, dom)
            targets = _resolve_call_targets(expr)
            mg = memo_guards.get(expr.lineno)
            m_kind = None
            m_vars: Tuple[str, ...] = ()
            if mg is not None:
                m_kind = "preload" if mg[0] == "preload" else ("invariant" if not mg[1] else "per_key")
                m_vars = tuple(sorted(mg[1]))
            for tgt, cert, binding in targets:
                if tgt == qual:
                    continue
                dst_def = index_funcs.get(tgt)
                dst_sig = dst_def.signature if dst_def is not None else None
                amap = _build_arg_map(src_params, dst_sig, binding, expr)
                edges.append(CallEdgeSite(
                    src_qual=qual, dst_qual=tgt, certainty=cert, line=expr.lineno,
                    span=_node_span(expr), kind="call", dom_conds=dom, arg_map=amap,
                    call_node=expr, in_memo_kind=m_kind, memo_key_vars=m_vars,
                ))
            return
        if isinstance(expr, ast.Attribute):
            _walk_expr(expr.value, dom)
            ptargets = _resolve_prop_targets(expr)
            mg = memo_guards.get(expr.lineno)
            m_kind = None
            m_vars = ()
            if mg is not None:
                m_kind = "preload" if mg[0] == "preload" else ("invariant" if not mg[1] else "per_key")
                m_vars = tuple(sorted(mg[1]))
            for tgt, cert in ptargets:
                if tgt == qual:
                    continue
                edges.append(CallEdgeSite(
                    src_qual=qual, dst_qual=tgt, certainty=cert, line=expr.lineno,
                    span=_node_span(expr), kind="property", dom_conds=dom, arg_map={},
                    call_node=expr, in_memo_kind=m_kind, memo_key_vars=m_vars,
                ))
            return
        for ch in ast.iter_child_nodes(expr):
            _walk_expr(ch, dom)

    def _walk_block(stmts: Sequence[ast.stmt], dom: Tuple[Tuple[Any, ...], ...]) -> None:
        cur_dom = dom
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.Assign):
                _walk_expr(stmt.value, cur_dom)
                for t in stmt.targets:
                    _walk_expr(t, cur_dom)
                if len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                    val = _eval_static_str(stmt.value, {**mod_consts, **local_strs})
                    if val is not None and len(val) >= 10:
                        local_strs[stmt.targets[0].id] = val
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    _walk_expr(stmt.value, cur_dom)
                    if isinstance(stmt.target, ast.Name):
                        val = _eval_static_str(stmt.value, {**mod_consts, **local_strs})
                        if val is not None and len(val) >= 10:
                            local_strs[stmt.target.id] = val
            elif isinstance(stmt, ast.If):
                _walk_expr(stmt.test, cur_dom)
                pos_preds = tuple(_extract_test_preds(stmt.test, True))
                neg_preds = tuple(_extract_test_preds(stmt.test, False))
                _walk_block(stmt.body, cur_dom + pos_preds)
                _walk_block(stmt.orelse, cur_dom + neg_preds)
                if _block_always_exits(stmt.body) and not stmt.orelse:
                    cur_dom = cur_dom + neg_preds
                elif _block_always_exits(stmt.orelse) and stmt.orelse:
                    cur_dom = cur_dom + pos_preds
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                _walk_expr(stmt.iter, cur_dom)
                _walk_block(stmt.body, cur_dom)
                _walk_block(stmt.orelse, cur_dom)
            elif isinstance(stmt, ast.While):
                _walk_expr(stmt.test, cur_dom)
                _walk_block(stmt.body, cur_dom)
                _walk_block(stmt.orelse, cur_dom)
            elif isinstance(stmt, ast.With):
                for it in stmt.items:
                    _walk_expr(it.context_expr, cur_dom)
                _walk_block(stmt.body, cur_dom)
            elif isinstance(stmt, ast.Try):
                _walk_block(stmt.body, cur_dom)
                for h in stmt.handlers:
                    _walk_block(h.body, cur_dom)
                _walk_block(stmt.orelse, cur_dom)
                _walk_block(stmt.finalbody, cur_dom)
            else:
                for ch in ast.iter_child_nodes(stmt):
                    _walk_expr(ch, cur_dom)

    if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        _walk_block(fn.body, ())
    return direct_sqls, edges


# ---------------------------------------------------------------------------
# 8. V5 Fixed MayThrow (`v5_maythrow_overbroad_except`)
# ---------------------------------------------------------------------------

SAFE_PURE_BUILTINS = frozenset({
    "len", "bool", "str", "repr", "id", "isinstance", "issubclass", "type",
    "abs", "round", "min", "max", "sum", "any", "all", "enumerate", "zip",
    "range", "list", "tuple", "set", "frozenset", "dict", "sorted", "reversed",
    "ord", "chr", "hex", "oct", "bin", "hash", "cast",
})

SAFE_PURE_METHODS = frozenset({
    "strip", "lstrip", "rstrip", "lower", "upper", "casefold", "title", "capitalize",
    "startswith", "endswith", "split", "rsplit", "splitlines", "join", "replace",
    "find", "rfind", "count", "isdigit", "isnumeric", "isalpha", "isalnum", "isspace",
    "isascii", "zfill", "get", "keys", "values", "items", "copy", "setdefault",
    "clear", "append", "extend", "add", "discard", "union", "intersection",
    "difference", "issubset", "issuperset", "isoformat", "total_seconds",
    "debug", "info", "warning", "error", "exception", "critical",
})

CLOSED_THROW_BUILTINS: Dict[str, FrozenSet[str]] = {
    "int": frozenset({"ValueError", "TypeError"}),
    "float": frozenset({"ValueError", "TypeError"}),
    "Decimal": frozenset({"InvalidOperation", "ValueError", "TypeError"}),
    "complex": frozenset({"ValueError", "TypeError"}),
    "json.loads": frozenset({"JSONDecodeError", "TypeError"}),
    "json.dumps": frozenset({"TypeError", "ValueError"}),
    "datetime.fromisoformat": frozenset({"ValueError", "TypeError"}),
    "date.fromisoformat": frozenset({"ValueError", "TypeError"}),
    "time.fromisoformat": frozenset({"ValueError", "TypeError"}),
    "datetime.strptime": frozenset({"ValueError", "TypeError"}),
    "uuid.UUID": frozenset({"ValueError", "TypeError"}),
    "os.kill": frozenset({"OSError"}),
    "os.remove": frozenset({"OSError"}),
    "os.unlink": frozenset({"OSError"}),
    "os.replace": frozenset({"OSError"}),
    "os.rename": frozenset({"OSError"}),
    "os.stat": frozenset({"OSError"}),
    "os.lstat": frozenset({"OSError"}),
    "os.makedirs": frozenset({"OSError"}),
    "os.mkdir": frozenset({"OSError"}),
    "os.listdir": frozenset({"OSError"}),
    "os.path.getsize": frozenset({"OSError"}),
    "os.path.getmtime": frozenset({"OSError"}),
}

CLOSED_THROW_METHODS: Dict[str, FrozenSet[str]] = {
    "decode": frozenset({"UnicodeDecodeError"}),
    "encode": frozenset({"UnicodeEncodeError"}),
    "index": frozenset({"ValueError"}),
    "fromisoformat": frozenset({"ValueError", "TypeError"}),
    "strptime": frozenset({"ValueError", "TypeError"}),
}

EXC_SUBCLASSES: Dict[str, FrozenSet[str]] = {
    "OSError": frozenset({
        "OSError", "FileNotFoundError", "FileExistsError", "PermissionError",
        "IsADirectoryError", "NotADirectoryError", "ProcessLookupError",
        "TimeoutError", "BlockingIOError", "BrokenPipeError", "ConnectionError",
    }),
    "ValueError": frozenset({
        "ValueError", "JSONDecodeError", "UnicodeError",
        "UnicodeDecodeError", "UnicodeEncodeError", "UnicodeTranslateError",
    }),
    "UnicodeError": frozenset({
        "UnicodeError", "UnicodeDecodeError", "UnicodeEncodeError", "UnicodeTranslateError",
    }),
    "LookupError": frozenset({"LookupError", "KeyError", "IndexError"}),
    "ArithmeticError": frozenset({"ArithmeticError", "ZeroDivisionError", "OverflowError"}),
    "sqlite3.Error": frozenset({
        "sqlite3.Error", "OperationalError", "IntegrityError", "DatabaseError",
        "ProgrammingError", "InterfaceError", "DataError",
    }),
}

STR_RETURNING_METHODS = frozenset({
    "strip", "lstrip", "rstrip", "lower", "upper", "title", "replace",
    "join", "format", "decode", "zfill", "isoformat", "strftime",
})


def _subtract_caught(excs: Set[str], caught: Set[str]) -> Set[str]:
    expanded: Set[str] = set()
    for c in caught:
        expanded.add(c)
        if c in EXC_SUBCLASSES:
            expanded |= EXC_SUBCLASSES[c]
    return {e for e in excs if e not in expanded}


def _handler_caught_names(handler: ast.ExceptHandler) -> Tuple[bool, Set[str]]:
    if handler.type is None:
        return True, {"BaseException"}
    if isinstance(handler.type, ast.Name):
        if handler.type.id in ("Exception", "BaseException"):
            return True, {handler.type.id}
        return False, {handler.type.id}
    if isinstance(handler.type, ast.Attribute):
        ch = _attr_chain(handler.type)
        return False, {ch, handler.type.attr}
    if isinstance(handler.type, ast.Tuple):
        names: Set[str] = set()
        broad = False
        for elt in handler.type.elts:
            if isinstance(elt, ast.Name):
                if elt.id in ("Exception", "BaseException"):
                    broad = True
                names.add(elt.id)
            elif isinstance(elt, ast.Attribute):
                ch = _attr_chain(elt)
                names.add(ch)
                names.add(elt.attr)
        return broad, names
    return False, set()


def _initial_param_types_of_fn(fn: ast.AST) -> Tuple[Set[str], Set[str]]:
    """Extract only initial parameter type annotations (never scan body flow-insensitively!)."""
    dicts: Set[str] = set()
    strs: Set[str] = set()
    if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for a in (*getattr(fn.args, "posonlyargs", []), *fn.args.args, *fn.args.kwonlyargs):
            if a.annotation is not None:
                ann = _attr_chain(a.annotation)
                if not ann and isinstance(a.annotation, ast.Subscript):
                    ann = _attr_chain(a.annotation.value)
                tail = ann.split(".")[-1]
                if tail in ("dict", "Dict", "MutableMapping", "defaultdict"):
                    dicts.add(a.arg)
                elif tail == "str":
                    strs.add(a.arg)
    return dicts, strs


def _is_str_expr(expr: ast.AST, known_strs: Set[str]) -> bool:
    """Strictly check whether `expr` is provably a `str` from its current binding and value flow."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return True
    if isinstance(expr, ast.JoinedStr):
        return True
    if isinstance(expr, ast.Name) and expr.id in known_strs:
        return True
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Name) and expr.func.id in ("str", "repr", "format"):
            return True
        if isinstance(expr.func, ast.Attribute):
            attr = expr.func.attr
            if attr in ("isoformat", "strftime"):
                return True
            if attr == "decode" and isinstance(expr.func.value, ast.Constant) and isinstance(expr.func.value.value, bytes):
                return True
            if attr in STR_RETURNING_METHODS and _is_str_expr(expr.func.value, known_strs):
                return True
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        return _is_str_expr(expr.left, known_strs) and _is_str_expr(expr.right, known_strs)
    return False


def _is_dict_expr(expr: ast.AST, known_dicts: Set[str]) -> bool:
    if isinstance(expr, (ast.Dict, ast.DictComp)):
        return True
    if isinstance(expr, ast.Name) and expr.id in known_dicts:
        return True
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id in ("dict", "defaultdict"):
        return True
    return False


def _collect_assigned_names_in_stmts(stmts: Sequence[ast.stmt]) -> Set[str]:
    names: Set[str] = set()
    for st in stmts:
        for sub in ast.walk(st):
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(sub.name)
            elif isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
                names.add(sub.id)
            elif isinstance(sub, ast.ExceptHandler) and sub.name:
                names.add(sub.name)
    return names


def _target_names(target: ast.AST) -> Set[str]:
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}


def run_strict_maythrow_analysis(
    func_asts: Dict[str, Tuple[ast.AST, str, List[str]]],
    fn_edges: Dict[str, List[CallEdgeSite]],
    unresolved_sites: Set[Tuple[str, int, int, str]],
    changed: Set[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """V5 Fixed MayThrow (Flow-Sensitive):
    - Strict upper bound (`has_unknown=False`).
    - Tracks variable types strictly along current binding & proven value flow (kills inferred type on reassignment!).
    - Never guesses LHS type of `%` from RHS heuristics: `ast.Mod` is treated as string formatting ONLY when
      LHS is provably `str`; unproven `%` with non-numeric RHS marks `has_unknown=True` (advisory cue only).
    """
    edges_by_span: Dict[Tuple[str, Tuple[int, int, int, int]], List[CallEdgeSite]] = defaultdict(list)
    for q, elist in fn_edges.items():
        for e in elist:
            edges_by_span[(q, e.span)].append(e)

    def _is_protocol_or_stub(fn: ast.AST) -> bool:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return True
        if any(_attr_chain(d).endswith("abstractmethod") for d in fn.decorator_list):
            return True
        parent = getattr(fn, "_parent", None)
        if isinstance(parent, ast.ClassDef):
            for b in parent.bases:
                if _attr_chain(b).split(".")[-1] in ("Protocol", "ABC"):
                    return True
        body_no_doc = [
            s for s in fn.body
            if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str))
        ]
        if len(body_no_doc) == 1:
            only = body_no_doc[0]
            if isinstance(only, ast.Pass):
                return True
            if isinstance(only, ast.Expr) and isinstance(only.value, ast.Constant) and only.value.value is Ellipsis:
                return True
        return False

    stub_fns = {q for q, (fn, _, _) in func_asts.items() if _is_protocol_or_stub(fn)}
    fn_excs: Dict[str, Set[str]] = {q: set() for q in func_asts}
    fn_unk: Dict[str, bool] = {q: (q in stub_fns) for q in func_asts}
    init_param_types: Dict[str, Tuple[Set[str], Set[str]]] = {
        q: _initial_param_types_of_fn(fn) for q, (fn, _, _) in func_asts.items()
    }
    str_mod_fixed_count = 0

    def _eval_expr_maythrow(
        qual: str, rel: str, expr: ast.AST, known_dicts: Set[str], known_strs: Set[str]
    ) -> Tuple[Set[str], bool]:
        nonlocal str_mod_fixed_count
        excs: Set[str] = set()
        unk = False

        if isinstance(expr, ast.Lambda):
            return excs, False

        if isinstance(expr, ast.Call):
            for a in expr.args:
                ce, cu = _eval_expr_maythrow(qual, rel, a, known_dicts, known_strs)
                excs |= ce
                unk = unk or cu
            for kw in expr.keywords:
                ce, cu = _eval_expr_maythrow(qual, rel, kw.value, known_dicts, known_strs)
                excs |= ce
                unk = unk or cu
            if not isinstance(expr.func, (ast.Name, ast.Attribute)):
                ce, cu = _eval_expr_maythrow(qual, rel, expr.func, known_dicts, known_strs)
                excs |= ce
                unk = unk or cu
            elif isinstance(expr.func, ast.Attribute):
                ce, cu = _eval_expr_maythrow(qual, rel, expr.func.value, known_dicts, known_strs)
                excs |= ce
                unk = unk or cu

            chain = _attr_chain(expr.func)
            tail = chain.split(".")[-1] if chain else ""
            c_edges = [e for e in edges_by_span.get((qual, _node_span(expr)), ()) if e.kind == "call"]
            if c_edges:
                has_unres = (
                    isinstance(expr.func, ast.Attribute)
                    and (rel, expr.func.lineno, expr.func.col_offset, expr.func.attr) in unresolved_sites
                )
                if has_unres:
                    return excs, True
                for e in c_edges:
                    excs |= fn_excs.get(e.dst_qual, set())
                    if fn_unk.get(e.dst_qual, True if e.certainty == "may" else False):
                        unk = True
                return excs, unk

            if isinstance(expr.func, ast.Name):
                if expr.func.id in SAFE_PURE_BUILTINS:
                    return excs, unk
                if expr.func.id in CLOSED_THROW_BUILTINS:
                    excs |= CLOSED_THROW_BUILTINS[expr.func.id]
                    return excs, unk
                if expr.func.id == "getattr":
                    if len(expr.args) == 2:
                        excs.add("AttributeError")
                    return excs, unk
                return excs, True

            if chain in CLOSED_THROW_BUILTINS:
                excs |= CLOSED_THROW_BUILTINS[chain]
                return excs, unk
            if isinstance(expr.func, ast.Attribute):
                root = chain.split(".")[0] if chain else ""
                if root in ("ctypes", "subprocess", "shutil", "sqlite3", "urllib", "socket", "zipfile", "tarfile", "openpyxl", "flask", "werkzeug", "threading", "multiprocessing", "importlib"):
                    return excs, True
                # NEVER guess pure methods by short method name on arbitrary unknown receivers!
                # Only treat built-in methods as known when receiver is provably a str/dict/container literal
                # under its CURRENT flow-sensitive binding.
                recv = expr.func.value
                recv_is_known_builtin = (
                    _is_str_expr(recv, known_strs)
                    or _is_dict_expr(recv, known_dicts)
                    or isinstance(recv, (ast.List, ast.ListComp, ast.Set, ast.SetComp, ast.Tuple))
                    or (isinstance(recv, ast.Constant) and isinstance(recv.value, (str, bytes)))
                )
                if recv_is_known_builtin:
                    if tail in SAFE_PURE_METHODS:
                        return excs, unk
                    if tail in CLOSED_THROW_METHODS:
                        excs |= CLOSED_THROW_METHODS[tail]
                        return excs, unk
            return excs, True

        if isinstance(expr, ast.Subscript):
            ce, cu = _eval_expr_maythrow(qual, rel, expr.value, known_dicts, known_strs)
            excs |= ce
            unk = unk or cu
            ce2, cu2 = _eval_expr_maythrow(qual, rel, expr.slice, known_dicts, known_strs)
            excs |= ce2
            unk = unk or cu2
            if isinstance(expr.ctx, ast.Store):
                slice_node = _subscript_slice(expr)
                if isinstance(expr.value, ast.Name) and expr.value.id in known_dicts and isinstance(slice_node, ast.Constant):
                    return excs, unk
                excs |= {"TypeError", "IndexError"}
            else:
                excs |= {"KeyError", "IndexError", "TypeError"}
            return excs, unk

        if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Div, ast.FloorDiv, ast.Mod)):
            ce, cu = _eval_expr_maythrow(qual, rel, expr.left, known_dicts, known_strs)
            excs |= ce
            unk = unk or cu
            ce2, cu2 = _eval_expr_maythrow(qual, rel, expr.right, known_dicts, known_strs)
            excs |= ce2
            unk = unk or cu2
            if isinstance(expr.op, ast.Mod):
                # Strictly require LHS to be provably `str` under current binding — NEVER guess LHS type from RHS!
                if _is_str_expr(expr.left, known_strs):
                    str_mod_fixed_count += 1
                    excs |= {"TypeError", "ValueError"}
                    # `'%(level)s' % {}` or `'%(k)s' % d` raises KeyError unless RHS is provably a tuple or scalar!
                    if not isinstance(expr.right, (ast.Tuple, ast.Constant)):
                        excs.add("KeyError")
                    return excs, unk
                # If LHS is NOT proven str and RHS is a tuple/dict/str (or unknown non-numeric),
                # we cannot prove whether `%` is str-formatting, numeric mod, or custom `__mod__` -> mark unknown!
                if (
                    isinstance(expr.right, (ast.Tuple, ast.Dict, ast.DictComp, ast.JoinedStr))
                    or (isinstance(expr.right, ast.Constant) and isinstance(expr.right.value, str))
                    or _is_str_expr(expr.right, known_strs)
                    or _is_dict_expr(expr.right, known_dicts)
                ):
                    return excs | {"TypeError"}, True
            if not (isinstance(expr.right, ast.Constant) and isinstance(expr.right.value, (int, float)) and expr.right.value != 0):
                excs.add("ZeroDivisionError")
            return excs, unk

        if isinstance(expr, ast.Attribute):
            ce, cu = _eval_expr_maythrow(qual, rel, expr.value, known_dicts, known_strs)
            excs |= ce
            unk = unk or cu
            p_edges = [e for e in edges_by_span.get((qual, _node_span(expr)), ()) if e.kind == "property"]
            for e in p_edges:
                excs |= fn_excs.get(e.dst_qual, set())
                if fn_unk.get(e.dst_qual, False):
                    unk = True
            return excs, unk

        for ch in ast.iter_child_nodes(expr):
            ce, cu = _eval_expr_maythrow(qual, rel, ch, known_dicts, known_strs)
            excs |= ce
            unk = unk or cu
        return excs, unk

    def _eval_stmts_maythrow(
        qual: str,
        rel: str,
        stmts: Sequence[ast.stmt],
        known_dicts: Set[str],
        known_strs: Set[str],
        active_caught: Optional[Set[str]] = None,
        active_caught_unk: bool = False,
        try_entry_states: Optional[Dict[int, Tuple[Set[str], Set[str]]]] = None,
    ) -> Tuple[Set[str], bool, Set[str], Set[str]]:
        excs: Set[str] = set()
        unk = False
        cur_dicts = set(known_dicts)
        cur_strs = set(known_strs)

        for st in stmts:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                cur_dicts.discard(st.name)
                cur_strs.discard(st.name)
                continue
            if isinstance(st, (ast.Import, ast.ImportFrom)):
                for al in st.names:
                    bname = al.asname or al.name.split(".")[0]
                    cur_dicts.discard(bname)
                    cur_strs.discard(bname)
                unk = True
                continue
            if isinstance(st, ast.Raise):
                if st.exc is None:
                    if active_caught is not None:
                        excs |= active_caught
                    else:
                        excs.add("RuntimeError")
                    if active_caught_unk:
                        unk = True
                elif isinstance(st.exc, ast.Call):
                    ch = _attr_chain(st.exc.func)
                    if ch:
                        excs.add(ch.split(".")[-1])
                    else:
                        unk = True
                    for a in st.exc.args:
                        ce, cu = _eval_expr_maythrow(qual, rel, a, cur_dicts, cur_strs)
                        excs |= ce
                        unk = unk or cu
                elif isinstance(st.exc, ast.Name):
                    excs.add(st.exc.id)
                else:
                    unk = True
                continue
            if isinstance(st, ast.Try):
                if try_entry_states is not None:
                    try_entry_states[id(st)] = (set(cur_dicts), set(cur_strs))
                be, bu, bd, bs = _eval_stmts_maythrow(
                    qual, rel, st.body, cur_dicts, cur_strs, active_caught, active_caught_unk, try_entry_states
                )
                rem_excs = set(be)
                rem_unk = bu
                h_out_excs: Set[str] = set()
                h_out_unk = False
                # At handler entry, any variable reassigned inside `st.body` has unknown state
                mut_in_try = _collect_assigned_names_in_stmts(st.body)
                h_entry_d = cur_dicts - mut_in_try
                h_entry_s = cur_strs - mut_in_try
                post_dicts = set(bd)
                post_strs = set(bs)
                for h in st.handlers:
                    is_broad, cnames = _handler_caught_names(h)
                    if is_broad:
                        caught_here = set(rem_excs)
                        caught_unk_here = rem_unk
                        rem_excs.clear()
                        rem_unk = False
                    else:
                        caught_here = rem_excs - _subtract_caught(rem_excs, cnames)
                        caught_unk_here = False
                        rem_excs = _subtract_caught(rem_excs, cnames)
                    hd0 = set(h_entry_d)
                    hs0 = set(h_entry_s)
                    if h.name:
                        hd0.discard(h.name)
                        hs0.discard(h.name)
                    he, hu, hd, hs = _eval_stmts_maythrow(
                        qual, rel, h.body, hd0, hs0, caught_here, caught_unk_here, try_entry_states
                    )
                    h_out_excs |= he
                    h_out_unk = h_out_unk or hu
                    post_dicts &= hd
                    post_strs &= hs
                excs |= rem_excs | h_out_excs
                unk = unk or rem_unk or h_out_unk
                if st.orelse:
                    oe, ou, od, os_ = _eval_stmts_maythrow(
                        qual, rel, st.orelse, bd, bs, active_caught, active_caught_unk, try_entry_states
                    )
                    excs |= oe
                    unk = unk or ou
                    post_dicts &= od
                    post_strs &= os_
                cur_dicts, cur_strs = post_dicts, post_strs
                if st.finalbody:
                    fe, fu, cur_dicts, cur_strs = _eval_stmts_maythrow(
                        qual, rel, st.finalbody, cur_dicts, cur_strs, active_caught, active_caught_unk, try_entry_states
                    )
                    excs |= fe
                    unk = unk or fu
                continue
            if isinstance(st, ast.If):
                te, tu = _eval_expr_maythrow(qual, rel, st.test, cur_dicts, cur_strs)
                excs |= te
                unk = unk or tu
                e1, u1, d1, s1 = _eval_stmts_maythrow(
                    qual, rel, st.body, cur_dicts, cur_strs, active_caught, active_caught_unk, try_entry_states
                )
                e2, u2, d2, s2 = _eval_stmts_maythrow(
                    qual, rel, st.orelse, cur_dicts, cur_strs, active_caught, active_caught_unk, try_entry_states
                )
                excs |= e1 | e2
                unk = unk or u1 or u2
                cur_dicts = d1 & d2
                cur_strs = s1 & s2
                continue
            if isinstance(st, (ast.For, ast.AsyncFor)):
                ie, iu = _eval_expr_maythrow(qual, rel, st.iter, cur_dicts, cur_strs)
                excs |= ie
                unk = unk or iu
                mut = _collect_assigned_names_in_stmts(st.body) | _target_names(st.target)
                loop_d = cur_dicts - mut
                loop_s = cur_strs - mut
                e1, u1, _, _ = _eval_stmts_maythrow(
                    qual, rel, st.body, loop_d, loop_s, active_caught, active_caught_unk, try_entry_states
                )
                e2, u2, d2, s2 = _eval_stmts_maythrow(
                    qual, rel, st.orelse, loop_d, loop_s, active_caught, active_caught_unk, try_entry_states
                )
                excs |= e1 | e2
                unk = unk or u1 or u2
                cur_dicts = loop_d & d2
                cur_strs = loop_s & s2
                continue
            if isinstance(st, ast.While):
                mut = _collect_assigned_names_in_stmts(st.body)
                loop_d = cur_dicts - mut
                loop_s = cur_strs - mut
                te, tu = _eval_expr_maythrow(qual, rel, st.test, loop_d, loop_s)
                excs |= te
                unk = unk or tu
                e1, u1, _, _ = _eval_stmts_maythrow(
                    qual, rel, st.body, loop_d, loop_s, active_caught, active_caught_unk, try_entry_states
                )
                e2, u2, d2, s2 = _eval_stmts_maythrow(
                    qual, rel, st.orelse, loop_d, loop_s, active_caught, active_caught_unk, try_entry_states
                )
                excs |= e1 | e2
                unk = unk or u1 or u2
                cur_dicts = loop_d & d2
                cur_strs = loop_s & s2
                continue
            if isinstance(st, ast.With):
                for it in st.items:
                    c_chain = _attr_chain(it.context_expr.func) if isinstance(it.context_expr, ast.Call) else _attr_chain(it.context_expr)
                    if not (c_chain.endswith("closing") or "LOCK" in c_chain or "MUTEX" in c_chain):
                        unk = True
                    ce, cu = _eval_expr_maythrow(qual, rel, it.context_expr, cur_dicts, cur_strs)
                    excs |= ce
                    unk = unk or cu
                    if it.optional_vars is not None:
                        for nm in _target_names(it.optional_vars):
                            cur_dicts.discard(nm)
                            cur_strs.discard(nm)
                e1, u1, cur_dicts, cur_strs = _eval_stmts_maythrow(
                    qual, rel, st.body, cur_dicts, cur_strs, active_caught, active_caught_unk, try_entry_states
                )
                excs |= e1
                unk = unk or u1
                continue
            if isinstance(st, ast.Assign):
                ce, cu = _eval_expr_maythrow(qual, rel, st.value, cur_dicts, cur_strs)
                excs |= ce
                unk = unk or cu
                rhs_is_dict = _is_dict_expr(st.value, cur_dicts)
                rhs_is_str = _is_str_expr(st.value, cur_strs)
                for tgt in st.targets:
                    if isinstance(tgt, ast.Name):
                        if rhs_is_dict:
                            cur_dicts.add(tgt.id)
                            cur_strs.discard(tgt.id)
                        elif rhs_is_str:
                            cur_strs.add(tgt.id)
                            cur_dicts.discard(tgt.id)
                        else:
                            # Reassignment to non-dict/non-str KILLS previous inferred type!
                            cur_dicts.discard(tgt.id)
                            cur_strs.discard(tgt.id)
                    else:
                        te, tu = _eval_expr_maythrow(qual, rel, tgt, cur_dicts, cur_strs)
                        excs |= te
                        unk = unk or tu
                        for nm in _target_names(tgt):
                            if not isinstance(tgt, ast.Subscript):
                                cur_dicts.discard(nm)
                                cur_strs.discard(nm)
                continue
            if isinstance(st, ast.AnnAssign):
                if st.value is not None:
                    ce, cu = _eval_expr_maythrow(qual, rel, st.value, cur_dicts, cur_strs)
                    excs |= ce
                    unk = unk or cu
                    if isinstance(st.target, ast.Name):
                        if _is_dict_expr(st.value, cur_dicts):
                            cur_dicts.add(st.target.id)
                            cur_strs.discard(st.target.id)
                        elif _is_str_expr(st.value, cur_strs):
                            cur_strs.add(st.target.id)
                            cur_dicts.discard(st.target.id)
                        else:
                            cur_dicts.discard(st.target.id)
                            cur_strs.discard(st.target.id)
                continue
            if isinstance(st, ast.AugAssign):
                ce, cu = _eval_expr_maythrow(qual, rel, st.value, cur_dicts, cur_strs)
                excs |= ce
                unk = unk or cu
                if isinstance(st.target, ast.Name):
                    # Only `str += str` preserves str; anything else kills prior type!
                    if not (isinstance(st.op, ast.Add) and st.target.id in cur_strs and _is_str_expr(st.value, cur_strs)):
                        cur_dicts.discard(st.target.id)
                        cur_strs.discard(st.target.id)
                continue
            if isinstance(st, ast.Delete):
                for t in st.targets:
                    if isinstance(t, ast.Name):
                        cur_dicts.discard(t.id)
                        cur_strs.discard(t.id)
                continue
            if isinstance(st, ast.Assert):
                excs.add("AssertionError")
            for ch in ast.iter_child_nodes(st):
                ce, cu = _eval_expr_maythrow(qual, rel, ch, cur_dicts, cur_strs)
                excs |= ce
                unk = unk or cu
        return excs, unk, cur_dicts, cur_strs

    for _ in range(8):
        changed_any = False
        for q, (fn, rel, _lines) in func_asts.items():
            if q in stub_fns or not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            kd, ks = init_param_types[q]
            e, u, _, _ = _eval_stmts_maythrow(q, rel, fn.body, kd, ks)
            if e != fn_excs[q] or u != fn_unk[q]:
                fn_excs[q] = e
                fn_unk[q] = u
                changed_any = True
        if not changed_any:
            break

    hits: List[Dict[str, Any]] = []
    suppressed_unknown = 0
    total_broad_handlers = 0

    for q, (fn, rel, lines) in func_asts.items():
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        bucket = common.bucket_of(rel, changed)
        sym = q.split("::", 1)[1]
        kd0, ks0 = init_param_types[q]
        try_states: Dict[int, Tuple[Set[str], Set[str]]] = {}
        _eval_stmts_maythrow(q, rel, fn.body, kd0, ks0, try_entry_states=try_states)

        for node in _walk_fn_body(fn):
            if not isinstance(node, ast.Try):
                continue
            kd, ks = try_states.get(id(node), (kd0, ks0))
            be, bu, _, _ = _eval_stmts_maythrow(q, rel, node.body, kd, ks)
            rem_excs = set(be)
            rem_unk = bu

            for handler in node.handlers:
                is_broad, cnames = _handler_caught_names(handler)
                if not is_broad:
                    rem_excs = _subtract_caught(rem_excs, cnames)
                    continue

                total_broad_handlers += 1
                if handler.body and isinstance(handler.body[-1], ast.Raise):
                    break
                if any(isinstance(s, ast.Raise) and s.exc is None for s in handler.body):
                    break

                if rem_unk:
                    suppressed_unknown += 1
                    break

                if "Exception" in rem_excs or "BaseException" in rem_excs:
                    break
                if len(rem_excs) <= 3:
                    hits.append({
                        "rule": "v5_maythrow_overbroad_except",
                        "motif": "K",
                        "path": rel,
                        "line": handler.lineno,
                        "symbol": sym,
                        "bucket": bucket,
                        "may_throw": sorted(rem_excs),
                        "has_unknown": False,
                        "tier": "high",
                        "detail": (
                            f"严格上限 MayThrow 实证 (has_unknown=False): try 块剩余可能异常集封闭为 "
                            f"{sorted(rem_excs)}，却使用宽泛 except 吞错/降级"
                        ),
                        "snippet": common.snippet_at(lines, handler.lineno),
                    })
                break

    stats = {
        "total_broad_handlers": total_broad_handlers,
        "suppressed_by_has_unknown": suppressed_unknown,
        "flagged_closed_set": len(hits),
        "functions_with_unknown_top": sum(1 for v in fn_unk.values() if v),
        "string_percent_format_sites_handled": str_mod_fixed_count,
    }
    return hits, stats


# ---------------------------------------------------------------------------
# 9. V5 Fixed tx_write_then_reread (`v5_tx_write_then_reread`)
# ---------------------------------------------------------------------------

def _call_tail_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return ""


def _is_tx_cm_call(node: ast.AST) -> Tuple[bool, bool]:
    if isinstance(node, ast.Call):
        tail = _call_tail_name(node).lower()
        if tail in (
            "transaction", "begin_transaction", "savepoint",
            "write_transaction", "immediate_transaction", "read_transaction",
        ):
            is_w = "write" in tail or "immediate" in tail
            for kw in node.keywords:
                if kw.arg in ("begin_immediate", "immediate", "write", "mode"):
                    if isinstance(kw.value, ast.Constant) and kw.value.value in (True, "immediate", "write"):
                        is_w = True
            return True, is_w
    return False, False


def _is_require_tx_call(node: ast.Call) -> Tuple[bool, bool]:
    tail = _call_tail_name(node).lower()
    if re.search(r"require_.*transaction", tail):
        is_read_only = "read" in tail
        is_write = "write" in tail
        return True, (is_write or not is_read_only)
    return False, False


@dataclass(frozen=True)
class OrderedSqlEvent:
    op: str  # "WRITE" | "READ"
    write_kind: str
    table: str
    is_batch: bool
    sql_snippet: str
    key_cols: Tuple[str, ...]
    read_cols: Tuple[str, ...]
    joined_tables: Tuple[str, ...]
    has_aggregate: bool
    line: int          # Line in current function (callsite or direct SQL line)
    leaf_sql_line: int # Line of actual execute() in the leaf function
    exec_call_id: int  # AST id of the execute() Call node
    hops: int
    chain: Tuple[str, ...]
    certainty: str


TRIGGER_OR_AUTO_COLS = frozenset({"id", "rowid", "ref", "created_at", "updated_at", "revision"})
_IDENTITY_TRIGGER_TARGET_TABLES = frozenset({"WorkbenchEntityRefs", "WorkbenchPlanSourceRefs"})
_RE_TRIG_WRITE_TBL = re.compile(
    r"\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)\s+[\"`\[]?([A-Za-z_][A-Za-z0-9_]*)[\"`\]]?",
    re.IGNORECASE,
)


def _load_schema_identity_trigger_targets() -> Dict[str, Set[str]]:
    """Map each source table to identity tables (WorkbenchEntityRefs / WorkbenchPlanSourceRefs) written by its SQLite triggers."""
    import sqlite3

    from core.infrastructure.schema_declaration import load_schema_sql
    from core.infrastructure.sqlite_udf import configure_connection

    conn = sqlite3.connect(":memory:")
    try:
        configure_connection(conn)
        conn.executescript(load_schema_sql())
        targets: Dict[str, Set[str]] = defaultdict(set)
        for tbl_name, trig_sql in conn.execute(
            "SELECT tbl_name, sql FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL"
        ).fetchall():
            if not tbl_name or not trig_sql:
                continue
            for m in _RE_TRIG_WRITE_TBL.finditer(trig_sql):
                tgt = m.group(1)
                if tgt in _IDENTITY_TRIGGER_TARGET_TABLES and tgt != tbl_name:
                    targets[tbl_name].add(tgt)
        return dict(targets)
    finally:
        conn.close()


def run_tx_write_then_reread_analysis(
    func_asts: Dict[str, Tuple[ast.AST, str, List[str]]],
    direct_sqls: Dict[str, List[DirectSqlOp]],
    fn_edges: Dict[str, List[CallEdgeSite]],
    changed: Set[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """V5 Fixed `v5_tx_write_then_reread`:
    1. Top-level SQL verb separation already excludes `subquery_inside_dml` (`PartOperationRepository.{invalidate_op_type_confirmations,invalidate_supplier_confirmations}` in `part_operation_repo.py` = 0 FP!).
    2. Explicitly requires TWO SEPARATE SQL STATEMENTS (`leaf_sql_line` & `exec_call_id` distinct).
    3. Classifies post-write multi-row aggregate / derived-state sync reads (`GROUP BY`/`SUM`/`COUNT`
       or batch active-row scans that sync a derived summary table like `_sync_operation_states`) as
       `post_write_aggregation` and excludes them from active defects (recorded in stats).
    4. Expands schema identity-trigger write targets so `data/repositories/part_repo.py` (`PartRepository.create`
       inserting into `Parts` then point-reading trigger-generated `WorkbenchEntityRefs.ref`) is preserved as
       `trigger_or_derived_reread`.
    """
    trigger_ref_targets = _load_schema_identity_trigger_targets()
    edges_by_span: Dict[Tuple[str, Tuple[int, int, int, int]], List[CallEdgeSite]] = defaultdict(list)
    for q, elist in fn_edges.items():
        for e in elist:
            edges_by_span[(q, e.span)].append(e)

    # Identify leaf functions that perform multi-row active reads followed by upserting a DIFFERENT derived state table
    # (e.g. `WorkbenchExecutionReportRepository._sync_operation_states`).
    leaf_derived_state_sync_fns: Set[str] = set()
    for q, sops in direct_sqls.items():
        read_tables = {o.table for o in sops if o.op == "READ"}
        write_tables = {o.table for o in sops if o.op == "WRITE"}
        if read_tables and (write_tables - read_tables):
            # Also check if any READ in this function is batched / filtered active rows
            if any(o.op == "READ" and (o.is_batch or o.has_aggregate) for o in sops):
                leaf_derived_state_sync_fns.add(q)

    direct_by_line: Dict[str, Dict[int, List[DirectSqlOp]]] = defaultdict(lambda: defaultdict(list))
    for q, sops in direct_sqls.items():
        for op in sops:
            direct_by_line[q][op.line].append(op)

    def _collect_direct_events_ordered(q: str) -> List[OrderedSqlEvent]:
        evs: List[OrderedSqlEvent] = []
        for op in sorted(direct_sqls.get(q, ()), key=lambda o: (o.line, 0 if o.op == "WRITE" else 1)):
            evs.append(OrderedSqlEvent(
                op=op.op, write_kind=op.write_kind, table=op.table, is_batch=op.is_batch,
                sql_snippet=op.sql_snippet, key_cols=op.key_cols, read_cols=op.read_cols,
                joined_tables=op.joined_tables, has_aggregate=op.has_aggregate,
                line=op.line, leaf_sql_line=op.line, exec_call_id=op.exec_call_id,
                hops=0, chain=(q,), certainty="definite",
            ))
        return evs

    fn_summary: Dict[str, List[OrderedSqlEvent]] = {q: _collect_direct_events_ordered(q) for q in func_asts}

    def _extract_ordered_events_of_stmts(
        qual: str, stmts: Sequence[ast.stmt], cur_summaries: Dict[str, List[OrderedSqlEvent]], max_events: int = 80
    ) -> List[OrderedSqlEvent]:
        out: List[OrderedSqlEvent] = []
        seen_direct_lines: Set[int] = set()

        def _append(ev: OrderedSqlEvent) -> None:
            if len(out) < max_events:
                out.append(ev)

        def _visit_expr_ordered(expr: ast.AST) -> None:
            if isinstance(expr, ast.Lambda):
                return
            if isinstance(expr, ast.Call):
                for a in expr.args:
                    _visit_expr_ordered(a)
                for kw in expr.keywords:
                    _visit_expr_ordered(kw.value)
                _visit_expr_ordered(expr.func)
                ln = expr.lineno
                if ln not in seen_direct_lines and ln in direct_by_line.get(qual, {}):
                    seen_direct_lines.add(ln)
                    for op in direct_by_line[qual][ln]:
                        _append(OrderedSqlEvent(
                            op=op.op, write_kind=op.write_kind, table=op.table, is_batch=op.is_batch,
                            sql_snippet=op.sql_snippet, key_cols=op.key_cols, read_cols=op.read_cols,
                            joined_tables=op.joined_tables, has_aggregate=op.has_aggregate,
                            line=ln, leaf_sql_line=op.line, exec_call_id=op.exec_call_id,
                            hops=0, chain=(qual,), certainty="definite",
                        ))
                for e in edges_by_span.get((qual, _node_span(expr)), ()):
                    if e.certainty != "definite":
                        continue
                    for sub_ev in cur_summaries.get(e.dst_qual, ()):
                        if sub_ev.hops < 5 and qual not in sub_ev.chain:
                            _append(OrderedSqlEvent(
                                op=sub_ev.op, write_kind=sub_ev.write_kind, table=sub_ev.table,
                                is_batch=sub_ev.is_batch, sql_snippet=sub_ev.sql_snippet,
                                key_cols=sub_ev.key_cols, read_cols=sub_ev.read_cols,
                                joined_tables=sub_ev.joined_tables, has_aggregate=sub_ev.has_aggregate,
                                line=ln, leaf_sql_line=sub_ev.leaf_sql_line, exec_call_id=sub_ev.exec_call_id,
                                hops=sub_ev.hops + 1, chain=(qual, *sub_ev.chain),
                                certainty="definite" if (e.certainty == "definite" and sub_ev.certainty == "definite") else "may",
                            ))
                return
            if isinstance(expr, ast.Attribute):
                _visit_expr_ordered(expr.value)
                for e in edges_by_span.get((qual, _node_span(expr)), ()):
                    if e.certainty != "definite":
                        continue
                    for sub_ev in cur_summaries.get(e.dst_qual, ()):
                        if sub_ev.hops < 5 and qual not in sub_ev.chain:
                            _append(OrderedSqlEvent(
                                op=sub_ev.op, write_kind=sub_ev.write_kind, table=sub_ev.table,
                                is_batch=sub_ev.is_batch, sql_snippet=sub_ev.sql_snippet,
                                key_cols=sub_ev.key_cols, read_cols=sub_ev.read_cols,
                                joined_tables=sub_ev.joined_tables, has_aggregate=sub_ev.has_aggregate,
                                line=expr.lineno, leaf_sql_line=sub_ev.leaf_sql_line, exec_call_id=sub_ev.exec_call_id,
                                hops=sub_ev.hops + 1, chain=(qual, *sub_ev.chain), certainty=sub_ev.certainty,
                            ))
                return
            for ch in ast.iter_child_nodes(expr):
                _visit_expr_ordered(ch)

        def _visit_stmts(slist: Sequence[ast.stmt]) -> None:
            for st in slist:
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if isinstance(st, ast.If):
                    _visit_expr_ordered(st.test)
                    _visit_stmts(st.body)
                    _visit_stmts(st.orelse)
                elif isinstance(st, (ast.For, ast.AsyncFor)):
                    _visit_expr_ordered(st.iter)
                    _visit_stmts(st.body)
                    _visit_stmts(st.orelse)
                elif isinstance(st, ast.While):
                    _visit_expr_ordered(st.test)
                    _visit_stmts(st.body)
                    _visit_stmts(st.orelse)
                elif isinstance(st, ast.With):
                    for it in st.items:
                        _visit_expr_ordered(it.context_expr)
                    _visit_stmts(st.body)
                elif isinstance(st, ast.Try):
                    _visit_stmts(st.body)
                    for h in st.handlers:
                        _visit_stmts(h.body)
                    _visit_stmts(st.orelse)
                    _visit_stmts(st.finalbody)
                else:
                    for ch in ast.iter_child_nodes(st):
                        _visit_expr_ordered(ch)
                    ln = getattr(st, "lineno", 0)
                    if ln not in seen_direct_lines and ln in direct_by_line.get(qual, {}):
                        seen_direct_lines.add(ln)
                        for op in direct_by_line[qual][ln]:
                            _append(OrderedSqlEvent(
                                op=op.op, write_kind=op.write_kind, table=op.table, is_batch=op.is_batch,
                                sql_snippet=op.sql_snippet, key_cols=op.key_cols, read_cols=op.read_cols,
                                joined_tables=op.joined_tables, has_aggregate=op.has_aggregate,
                                line=ln, leaf_sql_line=op.line, exec_call_id=op.exec_call_id,
                                hops=0, chain=(qual,), certainty="definite",
                            ))

        _visit_stmts(stmts)
        dedup: List[OrderedSqlEvent] = []
        last_sig: Optional[Tuple[str, str, str, int]] = None
        for ev in out:
            sig = (ev.op, ev.table, ev.chain[-1], ev.leaf_sql_line)
            if sig != last_sig:
                dedup.append(ev)
                last_sig = sig
        return dedup

    for _it in range(5):
        next_summary: Dict[str, List[OrderedSqlEvent]] = {}
        changed_any = False
        for q, (fn, _rel, _lines) in func_asts.items():
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                next_summary[q] = []
                continue
            evs = _extract_ordered_events_of_stmts(q, fn.body, fn_summary)
            next_summary[q] = evs
            if len(evs) != len(fn_summary.get(q, ())):
                changed_any = True
        fn_summary = next_summary
        if not changed_any:
            break

    # Runtime transaction scopes
    tx_roots: Set[str] = set()
    tx_with_blocks: List[Tuple[str, ast.With]] = []

    def _has_inline_in_tx_guard(fn: ast.AST) -> bool:
        for n in _walk_fn_body(fn):
            if isinstance(n, ast.If) and _block_always_exits(n.body):
                if isinstance(n.test, ast.UnaryOp) and isinstance(n.test.op, ast.Not):
                    if isinstance(n.test.operand, ast.Attribute) and n.test.operand.attr == "in_transaction":
                        return True
                elif isinstance(n.test, ast.BoolOp) and isinstance(n.test.op, ast.Or):
                    for v in n.test.values:
                        if isinstance(v, ast.UnaryOp) and isinstance(v.op, ast.Not) and isinstance(v.operand, ast.Attribute) and v.operand.attr == "in_transaction":
                            return True
        return False

    tx_wrapper_quals: Set[str] = set()
    for q, (fn, _rel, _lines) in func_asts.items():
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if _has_inline_in_tx_guard(fn):
            tx_roots.add(q)
        for n in _walk_fn_body(fn):
            if isinstance(n, ast.With):
                tx_flags = [_is_tx_cm_call(it.context_expr) for it in n.items]
                if any(f[0] for f in tx_flags):
                    tx_wrapper_quals.add(q)
                    tx_with_blocks.append((q, n))
                    for sub in _walk_stmt_no_nested(n):
                        if isinstance(sub, (ast.Call, ast.Attribute)):
                            for e in edges_by_span.get((q, _node_span(sub)), ()):
                                if e.certainty == "definite":
                                    tx_roots.add(e.dst_qual)
            elif isinstance(n, ast.Call):
                if isinstance(n.func, ast.Attribute) and n.func.attr == "enter_context" and n.args:
                    is_tx, _is_w = _is_tx_cm_call(n.args[0])
                    if is_tx:
                        tx_roots.add(q)
                is_req, _is_w_req = _is_require_tx_call(n)
                if is_req:
                    tx_roots.add(q)

    for q, (fn, rel, _lines) in func_asts.items():
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        nested_by_name: Dict[str, str] = {}
        for sub in ast.walk(fn):
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub is not fn:
                for cand_q, (cfn, crel, _) in func_asts.items():
                    if cfn is sub and crel == rel:
                        nested_by_name[sub.name] = cand_q
                        break
        if not nested_by_name:
            continue
        for e in fn_edges.get(q, ()):
            if e.dst_qual in tx_wrapper_quals and isinstance(e.call_node, ast.Call):
                for a in list(e.call_node.args) + [kw.value for kw in e.call_node.keywords]:
                    if isinstance(a, ast.Name) and a.id in nested_by_name:
                        tx_roots.add(nested_by_name[a.id])

    tx_scope: Set[str] = set(tx_roots)
    queue = list(tx_scope)
    while queue:
        cur = queue.pop()
        for e in fn_edges.get(cur, ()):
            if e.certainty == "definite" and e.dst_qual not in tx_scope:
                tx_scope.add(e.dst_qual)
                queue.append(e.dst_qual)

    def _classify_reread_v5(write_ev: OrderedSqlEvent, read_ev: OrderedSqlEvent) -> Optional[str]:
        up_read = read_ev.sql_snippet.upper()
        if write_ev.write_kind == "DELETE":
            if (
                re.search(r"\bSELECT\s+1\b", up_read)
                or read_ev.has_aggregate
                or any(c.strip() == "1" for c in read_ev.read_cols)
            ):
                return None

        # V5 FIX: Post-write multi-row aggregation / derived-state reduction (e.g. `_sync_operation_states`)
        r_leaf = read_ev.chain[-1]
        if read_ev.has_aggregate:
            return "post_write_aggregation"
        if read_ev.is_batch and (
            r_leaf in leaf_derived_state_sync_fns
            or "VOIDED = 0" in up_read
            or "VOIDED=0" in up_read
            or "STATUS = 'ACTIVE'" in up_read
            or "STATUS='ACTIVE'" in up_read
        ):
            return "post_write_aggregation"

        # Trigger-generated / derived / joined reread
        if "WorkbenchEntityRefs" in read_ev.joined_tables or "WORKBENCHENTITYREFS" in up_read:
            return "trigger_or_derived_reread"
        if any(c.lower().endswith(".ref") or c.lower() == "ref" for c in read_ev.read_cols):
            return "trigger_or_derived_reread"
        if len(read_ev.joined_tables) > 0:
            return "trigger_or_derived_reread"
        if write_ev.write_kind in ("INSERT", "REPLACE"):
            for c in read_ev.read_cols:
                base = c.split(".")[-1].strip().lower()
                if base in TRIGGER_OR_AUTO_COLS and base not in {k.lower() for k in write_ev.key_cols}:
                    return "trigger_or_derived_reread"
        return "same_key_known_col_reread"

    best_rereads: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    excluded_post_write_agg: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

    def _maybe_record_reread(
        qual: str, rel: str, lines: List[str], bucket: str, sym: str,
        prev_write: Tuple[OrderedSqlEvent, int], read_ev: OrderedSqlEvent, read_line: int,
    ) -> None:
        w_ev, w_line = prev_write
        w_leaf = w_ev.chain[-1]
        r_leaf = read_ev.chain[-1]
        # V5 CRITICAL FIX: Must be TWO SEPARATE SQL STATEMENTS!
        if w_leaf == r_leaf and (w_ev.leaf_sql_line == read_ev.leaf_sql_line or (w_ev.exec_call_id and w_ev.exec_call_id == read_ev.exec_call_id)):
            return
        if w_leaf == r_leaf and w_line == read_line:
            return
        total_hops = w_ev.hops + read_ev.hops
        if total_hops < 1 or total_hops > 5:
            if not (w_line != read_line and total_hops == 0):
                return
        rkind = _classify_reread_v5(w_ev, read_ev)
        if rkind is None:
            return
        dedup_key = (w_leaf, r_leaf, read_ev.table)
        score = (total_hops, abs(read_line - w_line))
        w_chain_str = " -> ".join(c.split("::", 1)[1] for c in w_ev.chain)
        r_chain_str = " -> ".join(c.split("::", 1)[1] for c in read_ev.chain)
        rec = {
            "_score": score,
            "rule": "v5_tx_write_then_reread",
            "motif": "G",
            "path": rel,
            "line": read_line,
            "write_line": w_line,
            "write_leaf_sql_line": w_ev.leaf_sql_line,
            "read_leaf_sql_line": read_ev.leaf_sql_line,
            "symbol": sym,
            "bucket": bucket,
            "table": read_ev.table,
            "write_table": w_ev.table,
            "reread_kind": rkind,
            "tier": "high" if rkind == "same_key_known_col_reread" else "medium",
            "write_kind": w_ev.write_kind,
            "write_chain": w_chain_str,
            "read_chain": r_chain_str,
            "total_hops": total_hops,
            "detail": (
                f"运行时事务内独立语句写表 `{w_ev.table}` 经触发器派生表 `{read_ev.table}` 后回读 [{rkind}]: "
                f"L{w_line} `{w_chain_str}` ({w_ev.write_kind}) 后，L{read_line} `{r_chain_str}` 回读触发器派生表"
                if w_ev.table != read_ev.table
                else (
                    f"运行时事务内独立语句写后回读表 `{read_ev.table}` [{rkind}]: "
                    f"L{w_line} `{w_chain_str}` ({w_ev.write_kind}) 后，L{read_line} `{r_chain_str}` 回读同表"
                )
            ),
            "snippet": common.snippet_at(lines, read_line),
        }
        if rkind == "post_write_aggregation":
            prev_a = excluded_post_write_agg.get(dedup_key)
            if prev_a is None or score < prev_a["_score"]:
                excluded_post_write_agg[dedup_key] = rec
            return
        prev = best_rereads.get(dedup_key)
        if prev is not None and prev["_score"] <= score:
            return
        best_rereads[dedup_key] = rec

    def _record_written(
        written: Dict[str, Tuple[OrderedSqlEvent, int]], ev: OrderedSqlEvent, lineno: int
    ) -> None:
        written[ev.table] = (ev, lineno)
        for tgt in trigger_ref_targets.get(ev.table, ()):
            written[tgt] = (ev, lineno)

    def _scan_block_for_reread(
        qual: str, rel: str, lines: List[str], stmts: Sequence[ast.stmt],
        written_in: Dict[str, Tuple[OrderedSqlEvent, int]],
    ) -> Dict[str, Tuple[OrderedSqlEvent, int]]:
        written = dict(written_in)
        bucket = common.bucket_of(rel, changed)
        sym = qual.split("::", 1)[1]

        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.If):
                test_evs = _extract_ordered_events_of_stmts(qual, [ast.Expr(value=stmt.test)], fn_summary)
                for ev in test_evs:
                    if ev.op == "READ" and ev.table in written:
                        _maybe_record_reread(qual, rel, lines, bucket, sym, written[ev.table], ev, stmt.lineno)
                    elif ev.op == "WRITE":
                        _record_written(written, ev, stmt.lineno)
                w_then = _scan_block_for_reread(qual, rel, lines, stmt.body, written)
                w_else = _scan_block_for_reread(qual, rel, lines, stmt.orelse, written) if stmt.orelse else dict(written)
                if _block_always_exits(stmt.body) and not _block_always_exits(stmt.orelse):
                    written = w_else
                elif _block_always_exits(stmt.orelse) and stmt.orelse and not _block_always_exits(stmt.body):
                    written = w_then
                else:
                    merged = dict(written)
                    merged.update(w_then)
                    merged.update(w_else)
                    written = merged
                continue
            if isinstance(stmt, ast.With):
                written = _scan_block_for_reread(qual, rel, lines, stmt.body, written)
                continue
            if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                written = _scan_block_for_reread(qual, rel, lines, stmt.body, written)
                continue
            if isinstance(stmt, ast.Try):
                w_try = _scan_block_for_reread(qual, rel, lines, stmt.body, written)
                if stmt.orelse:
                    w_try = _scan_block_for_reread(qual, rel, lines, stmt.orelse, w_try)
                for h in stmt.handlers:
                    _scan_block_for_reread(qual, rel, lines, h.body, written)
                if stmt.finalbody:
                    w_try = _scan_block_for_reread(qual, rel, lines, stmt.finalbody, w_try)
                written = w_try
                continue

            stmt_evs = _extract_ordered_events_of_stmts(qual, [stmt], fn_summary)
            for ev in stmt_evs:
                if ev.op == "READ" and ev.table in written:
                    _maybe_record_reread(qual, rel, lines, bucket, sym, written[ev.table], ev, stmt.lineno)
                elif ev.op == "WRITE":
                    _record_written(written, ev, stmt.lineno)
        return written

    for q, with_node in tx_with_blocks:
        _fn, rel, lines = func_asts[q]
        _scan_block_for_reread(q, rel, lines, with_node.body, {})

    for q in sorted(tx_scope):
        if q not in func_asts:
            continue
        fn, rel, lines = func_asts[q]
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        _scan_block_for_reread(q, rel, lines, fn.body, {})

    hits: List[Dict[str, Any]] = []
    reread_kind_counts: Counter = Counter()
    for item in best_rereads.values():
        item.pop("_score", None)
        reread_kind_counts[item["reread_kind"]] += 1
        hits.append(item)

    excluded_agg_list: List[Dict[str, Any]] = []
    for item in excluded_post_write_agg.values():
        item.pop("_score", None)
        excluded_agg_list.append(item)

    stats = {
        "tx_with_blocks": len(tx_with_blocks),
        "tx_scope_functions": len(tx_scope),
        "active_reread_by_kind": dict(reread_kind_counts),
        "excluded_post_write_aggregation_count": len(excluded_agg_list),
        "excluded_post_write_aggregation": excluded_agg_list,
    }
    return hits, stats


# ---------------------------------------------------------------------------
# 10. V5 Refined Select N+1 (`v5_loop_select_n_plus_1`) & NEW DML N+1 (`v5_loop_dml_n_plus_1`)
# ---------------------------------------------------------------------------

def _is_chunked_loop(loop: ast.AST) -> bool:
    if isinstance(loop, (ast.For, ast.AsyncFor)):
        it = loop.iter
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "range" and len(it.args) == 3:
            step = it.args[2]
            is_step_gt1 = (
                (isinstance(step, ast.Constant) and isinstance(step.value, int) and step.value > 1)
                or isinstance(step, (ast.Name, ast.Attribute))
            )
            if is_step_gt1:
                loop_var = loop.target.id if isinstance(loop.target, ast.Name) else ""
                for n in ast.walk(loop):
                    if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Slice):
                        low = n.slice.lower
                        if loop_var and isinstance(low, ast.Name) and low.id == loop_var:
                            return True
                        if loop_var and n.slice.upper is not None and loop_var in _names_in(n.slice.upper):
                            return True
        if isinstance(it, ast.Call):
            tail = _attr_chain(it.func).lower().split(".")[-1]
            if tail in ("batched", "chunks", "chunked", "iter_chunks", "slice_chunks", "chunk_iter") or "chunk" in tail:
                return True
    elif isinstance(loop, ast.While):
        for n in ast.walk(loop):
            if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Slice):
                if n.slice.lower is not None or n.slice.upper is not None:
                    if isinstance(n.value, ast.Name):
                        return True
    return False


def _is_static_bounded_iter(
    it: ast.AST, mod_small_consts: Dict[str, int], enum_classes: Set[str], all_enum_names: Set[str]
) -> bool:
    cur = it
    for _ in range(3):
        if isinstance(cur, ast.Call):
            cname = _attr_chain(cur.func)
            tail = cname.split(".")[-1]
            if tail in ("enumerate", "reversed", "sorted", "list", "tuple", "set", "frozenset") and cur.args:
                cur = cur.args[0]
                continue
            if cname == "dict.fromkeys" and cur.args:
                cur = cur.args[0]
                continue
            if tail in ("items", "keys", "values") and isinstance(cur.func, ast.Attribute):
                cur = cur.func.value
                continue
        break
    if isinstance(cur, ast.GeneratorExp) and len(cur.generators) == 1:
        return _is_static_bounded_iter(cur.generators[0].iter, mod_small_consts, enum_classes, all_enum_names)
    if isinstance(cur, (ast.Tuple, ast.List, ast.Set)) and len(cur.elts) <= 5:
        return True
    if isinstance(cur, ast.Dict) and len(cur.keys) <= 5:
        return True
    if isinstance(cur, ast.Call) and isinstance(cur.func, ast.Name) and cur.func.id == "range":
        if len(cur.args) == 1 and isinstance(cur.args[0], ast.Constant) and isinstance(cur.args[0].value, int):
            return cur.args[0].value <= 5
        if len(cur.args) == 2 and all(isinstance(a, ast.Constant) and isinstance(a.value, int) for a in cur.args):
            return (cur.args[1].value - cur.args[0].value) <= 5
        if len(cur.args) == 1 and isinstance(cur.args[0], ast.Name) and cur.args[0].id in mod_small_consts:
            return mod_small_consts[cur.args[0].id] <= 5
    if isinstance(cur, ast.Name):
        if cur.id in mod_small_consts or cur.id in enum_classes or cur.id in all_enum_names:
            return True
    return False


_RETRY_VAR_TOKENS = ("attempt", "retry", "retries", "try_idx", "try_num", "claim_fail")
_TRANSIENT_RETRY_EXCS = ("RunClaimBusy", "OperationalError", "IntegrityError", "TimeoutError", "WorkbenchCommandRejected")
_STOP_TEST_TOKENS = ("stop", "shutdown", "running", "alive", "closed", "lock_free")


def _classify_non_n1_loop(loop: ast.AST) -> Optional[str]:
    """V5 FIX: Exclude retry loops, daemon/worker queue polling loops, and entry_value_range_guard loops."""
    if isinstance(loop, (ast.For, ast.AsyncFor)):
        tvars = _assigned_names(loop.target)
        if any(any(tok in v.lower() for tok in _RETRY_VAR_TOKENS) for v in tvars):
            return "retry_loop"
        if isinstance(loop.iter, ast.Call) and isinstance(loop.iter.func, ast.Name) and loop.iter.func.id == "range":
            arg_names = set()
            for a in loop.iter.args:
                arg_names |= _names_in(a)
            if any(any(tok in nm.lower() for tok in ("retry", "retries", "attempt", "max_try")) for nm in arg_names):
                return "retry_loop"
            # entry_value_range_guard: bounded candidate allocation probe (`for _ in range(N): ... if not exists: return`)
            has_return_in_if = any(
                isinstance(n, ast.If) and any(isinstance(s, ast.Return) for s in n.body)
                for n in loop.body
            )
            if has_return_in_if and len(loop.iter.args) == 1 and isinstance(loop.iter.args[0], ast.Constant):
                if isinstance(loop.iter.args[0].value, int) and loop.iter.args[0].value <= 20:
                    return "entry_value_range_guard"

    if isinstance(loop, ast.While):
        test_str = ast.dump(loop.test).lower()
        body_nodes = list(ast.walk(ast.Module(body=loop.body, type_ignores=[])))

        # 1. Daemon / worker queue polling loop: `while not self._stop.is_set(): ... queue.get(...)`
        #    or `while True: ... time.sleep(...) / deadline`
        has_sleep_or_wait = False
        has_queue_get = False
        for n in body_nodes:
            if isinstance(n, ast.Call):
                ch = _attr_chain(n.func).lower()
                if ch.endswith((".sleep", ".wait")) or ch == "sleep":
                    has_sleep_or_wait = True
                if ch.endswith(".get") and "queue" in ch:
                    has_queue_get = True
        if has_queue_get:
            return "daemon_polling_loop"
        if any(tok in test_str for tok in ("_stop", "stop_event", "shutdown", "is_set")):
            return "daemon_polling_loop"
        if isinstance(loop.test, ast.Constant) and loop.test.value is True and has_sleep_or_wait:
            return "daemon_polling_loop"

        # 2. Retry loop: catches transient busy/lock/db error and retries, returning on happy path
        for n in body_nodes:
            if isinstance(n, ast.Try):
                happy_returns = any(isinstance(s, ast.Return) for s in n.body)
                catches_transient = any(
                    h.type is not None and any(exc in ast.dump(h.type) for exc in _TRANSIENT_RETRY_EXCS)
                    for h in n.handlers
                )
                if happy_returns and catches_transient:
                    return "retry_loop"
        if any(tok in test_str for tok in ("retry", "retries", "attempt", "backoff")):
            return "retry_loop"

        # 3. entry_value_range_guard: batched allocation/serial-probing loop (`step = max(remaining, 64)`)
        if any(isinstance(n, ast.Name) and n.id in ("allocated", "remaining", "candidate", "serial") for n in body_nodes):
            if any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "range" for n in body_nodes):
                return "entry_value_range_guard"

    return None


def _loop_target_vars(loop: ast.AST) -> Set[str]:
    if isinstance(loop, (ast.For, ast.AsyncFor)):
        return _assigned_names(loop.target)
    if isinstance(loop, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        vs: Set[str] = set()
        for g in loop.generators:
            vs |= _assigned_names(g.target)
        return vs
    return set()


def _loop_body_local_deps(loop: ast.AST, target_vars: Set[str]) -> Set[str]:
    dep = set(target_vars)
    nodes = list(ast.walk(loop))
    for _ in range(2):
        for n in nodes:
            if isinstance(n, ast.Assign):
                if _names_in(n.value) & dep:
                    for t in n.targets:
                        dep |= _assigned_names(t)
            elif isinstance(n, ast.AnnAssign) and n.value is not None:
                if _names_in(n.value) & dep:
                    dep |= _assigned_names(n.target)
            elif isinstance(n, ast.NamedExpr):
                if _names_in(n.value) & dep:
                    dep |= _assigned_names(n.target)
    return dep


def _local_memo_in_loop(loop: ast.AST, call_node: ast.AST, dep_vars: Set[str]) -> Optional[str]:
    cur: Optional[ast.AST] = getattr(call_node, "_parent", None)
    while cur is not None and cur is not loop:
        if isinstance(cur, ast.If):
            test = cur.test
            if isinstance(test, ast.Compare) and len(test.ops) == 1:
                op = test.ops[0]
                if isinstance(op, ast.Is) and _is_const_none(test.comparators[0]):
                    lhs_names = _names_in(test.left)
                    if lhs_names and not (lhs_names & dep_vars):
                        return "memo_invariant"
                    return "memo_per_key"
                if isinstance(op, ast.NotIn):
                    key_names = _names_in(test.left)
                    return "memo_per_key" if (key_names & dep_vars) else "memo_invariant"
        cur = getattr(cur, "_parent", None)
    return None


@dataclass
class SqlWitness:
    op: str  # "READ" | "WRITE"
    write_kind: str
    table: str
    hops: int
    chain: Tuple[str, ...]
    certainty: str
    guard_kind: Optional[str]
    leaf_line: int
    sql_snippet: str


def run_loop_n_plus_1_analysis(
    facts: EffectFacts,
    changed: Set[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """V5 Refined Read N+1 (`v5_loop_select_n_plus_1`) & NEW Write-Side DML N+1 (`v5_loop_dml_n_plus_1`).
    - Keeps V4's path-condition pruning (`ReportDependencies._load -> ScheduleHistory` = 0 hits).
    - Excludes retry loops, daemon/worker polling loops, `entry_value_range_guard` loops,
      `guarded_preload` (moved to stats), `chunked`, `static_bounded`, `memo_invariant`, and `executemany`.
    """
    func_asts = facts.func_asts
    direct_sqls = facts.direct_sqls
    fn_edges = facts.fn_edges
    mod_small_consts = facts.mod_small_consts
    enum_classes_by_rel = facts.enum_classes_by_rel
    all_enum_names = facts.all_enum_names
    select_hits: List[Dict[str, Any]] = []
    dml_hits: List[Dict[str, Any]] = []
    select_bound_counts: Counter = Counter()
    dml_bound_counts: Counter = Counter()
    excluded_loop_counts: Counter = Counter()
    guarded_preload_samples: List[Dict[str, Any]] = []
    pruned_records: List[Dict[str, Any]] = []
    pruned_seen: Set[Tuple[str, int, str, str]] = set()

    edges_by_span: Dict[Tuple[str, Tuple[int, int, int, int]], List[CallEdgeSite]] = defaultdict(list)
    for q, elist in fn_edges.items():
        for e in elist:
            edges_by_span[(q, e.span)].append(e)

    cached_prop_fns: Set[str] = set()
    lru_cache_fns: Set[str] = set()
    for q, (fn, _r, _l) in func_asts.items():
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            decos = [_attr_chain(d.func if isinstance(d, ast.Call) else d) for d in fn.decorator_list]
            if any(d.endswith("cached_property") for d in decos):
                cached_prop_fns.add(q)
            if any(d.endswith("lru_cache") or d.endswith(".cache") or d == "cache" for d in decos):
                lru_cache_fns.add(q)

    def _find_sql_witnesses(
        entry_edge: CallEdgeSite,
        loop_dep_vars: Set[str],
        loop_caller_qual: str,
        loop_line: int,
        target_op: str,  # "READ" | "WRITE"
    ) -> List[SqlWitness]:
        entry_recv_dep = False
        if isinstance(entry_edge.call_node, ast.Call) and isinstance(entry_edge.call_node.func, ast.Attribute):
            entry_recv_dep = bool(_names_in(entry_edge.call_node.func.value) & loop_dep_vars)
        elif isinstance(entry_edge.call_node, ast.Attribute):
            entry_recv_dep = bool(_names_in(entry_edge.call_node.value) & loop_dep_vars)
        if not loop_dep_vars:
            entry_recv_dep = True

        init_env: Dict[str, Tuple[str, Any]] = {}
        init_param_loop_dep: Set[str] = set()
        for dst_p, (tag, val) in entry_edge.arg_map.items():
            if tag == "const":
                init_env[dst_p] = ("const", val)
        if isinstance(entry_edge.call_node, ast.Call):
            dst_fn_tuple = func_asts.get(entry_edge.dst_qual)
            if dst_fn_tuple is not None and isinstance(dst_fn_tuple[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
                dst_args = dst_fn_tuple[0].args
                pos_names = [a.arg for a in (*dst_args.posonlyargs, *dst_args.args)]
                if pos_names and pos_names[0] in ("self", "cls"):
                    pos_names = pos_names[1:]
                for idx_a, a in enumerate(entry_edge.call_node.args):
                    if _names_in(a) & loop_dep_vars and idx_a < len(pos_names):
                        init_param_loop_dep.add(pos_names[idx_a])
                for kw in entry_edge.call_node.keywords:
                    if kw.arg and (_names_in(kw.value) & loop_dep_vars):
                        init_param_loop_dep.add(kw.arg)
        if not loop_dep_vars:
            dst_fn_tuple = func_asts.get(entry_edge.dst_qual)
            if dst_fn_tuple is not None:
                init_param_loop_dep = _fn_param_names(dst_fn_tuple[0]) - {"self", "cls"}

        witnesses: Dict[Tuple[str, str], SqlWitness] = {}

        def _combine_guard(g1: Optional[str], g2: Optional[str]) -> Optional[str]:
            rank = {None: 0, "memo_per_key": 1, "preload": 2, "memo_invariant": 3}
            return g1 if rank[g1] >= rank[g2] else g2

        def _edge_guard(edge: CallEdgeSite, cur_loop_dep_params: Set[str]) -> Optional[str]:
            if edge.in_memo_kind is None:
                return None
            if edge.in_memo_kind == "preload":
                return "preload"
            if edge.in_memo_kind == "invariant":
                return "memo_invariant"
            if set(edge.memo_key_vars) & cur_loop_dep_params:
                return "memo_per_key"
            return "memo_invariant"

        def _dfs(
            cur_qual: str, env: Dict[str, Tuple[str, Any]], dep_params: Set[str],
            recv_dep: bool, depth: int, chain: Tuple[str, ...], cert: str,
            guard: Optional[str], visited: FrozenSet[str],
        ) -> None:
            if cur_qual in cached_prop_fns and not recv_dep:
                guard = _combine_guard(guard, "memo_invariant")
            elif cur_qual in lru_cache_fns:
                guard = _combine_guard(guard, "memo_per_key" if dep_params else "memo_invariant")

            for sop in direct_sqls.get(cur_qual, ()):
                if sop.op != target_op or sop.is_batch or sop.is_executemany:
                    continue
                failed_pred = _conds_feasible(sop.dom_conds, env)
                if failed_pred is not None:
                    pk = (loop_caller_qual, loop_line, sop.table, f"{cur_qual}:{sop.line}")
                    if pk not in pruned_seen:
                        pruned_seen.add(pk)
                        pruned_records.append({
                            "caller": loop_caller_qual,
                            "line": loop_line,
                            "op": target_op,
                            "table": sop.table,
                            "pruned_at": cur_qual,
                            "failed_pred": list(failed_pred),
                            "chain": " -> ".join(c.split("::", 1)[1] for c in chain),
                        })
                    continue
                op_guard = None
                if sop.in_memo_guard == "preload":
                    op_guard = "preload"
                elif sop.in_memo_guard == "invariant":
                    op_guard = "memo_invariant"
                elif sop.in_memo_guard == "per_key":
                    op_guard = "memo_per_key" if dep_params else "memo_invariant"
                tot_guard = _combine_guard(guard, op_guard)
                cand = SqlWitness(
                    op=target_op, write_kind=sop.write_kind, table=sop.table, hops=depth,
                    chain=chain, certainty=cert, guard_kind=tot_guard,
                    leaf_line=sop.line, sql_snippet=sop.sql_snippet,
                )
                wkey = (sop.table, sop.write_kind)
                prev = witnesses.get(wkey)
                if prev is None or (
                    (0 if cand.certainty == "definite" else 1, cand.hops)
                    < (0 if prev.certainty == "definite" else 1, prev.hops)
                ):
                    witnesses[wkey] = cand

            if depth >= 4:
                return

            for ne in fn_edges.get(cur_qual, ()):
                if ne.dst_qual in visited:
                    continue
                failed_pred = _conds_feasible(ne.dom_conds, env)
                if failed_pred is not None:
                    pk = (loop_caller_qual, loop_line, ne.dst_qual, str(failed_pred))
                    if pk not in pruned_seen:
                        pruned_seen.add(pk)
                        pruned_records.append({
                            "caller": loop_caller_qual,
                            "line": loop_line,
                            "pruned_callee": ne.dst_qual,
                            "pruned_at": cur_qual,
                            "failed_pred": list(failed_pred),
                            "chain": " -> ".join(c.split("::", 1)[1] for c in (*chain, ne.dst_qual)),
                        })
                    continue
                next_env: Dict[str, Tuple[str, Any]] = {}
                next_dep: Set[str] = set()
                for dp, (tag, val) in ne.arg_map.items():
                    if tag == "const":
                        next_env[dp] = ("const", val)
                    elif tag == "param":
                        if val in env:
                            next_env[dp] = env[val]
                        if val in dep_params:
                            next_dep.add(dp)
                if not next_dep and dep_params and isinstance(ne.call_node, ast.Call):
                    if _names_in(ne.call_node) & dep_params:
                        dst_t = func_asts.get(ne.dst_qual)
                        if dst_t is not None:
                            next_dep = _fn_param_names(dst_t[0]) - {"self", "cls"}
                next_recv_dep = False
                recv_expr = None
                if isinstance(ne.call_node, ast.Call) and isinstance(ne.call_node.func, ast.Attribute):
                    recv_expr = ne.call_node.func.value
                elif isinstance(ne.call_node, ast.Attribute):
                    recv_expr = ne.call_node.value
                if recv_expr is not None:
                    rnames = _names_in(recv_expr)
                    if "self" in rnames:
                        next_recv_dep = recv_dep
                    elif rnames & dep_params:
                        next_recv_dep = True
                next_cert = "definite" if (cert == "definite" and ne.certainty == "definite") else "may"
                next_guard = _combine_guard(guard, _edge_guard(ne, dep_params))
                _dfs(
                    ne.dst_qual, next_env, next_dep, next_recv_dep, depth + 1,
                    (*chain, ne.dst_qual), next_cert, next_guard, visited | {ne.dst_qual},
                )

        _dfs(
            entry_edge.dst_qual, init_env, init_param_loop_dep, entry_recv_dep,
            1, (entry_edge.dst_qual,), entry_edge.certainty, None,
            frozenset({loop_caller_qual, entry_edge.dst_qual}),
        )
        return list(witnesses.values())

    LOOP_TYPES = (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)

    for qual, (fn, rel, lines) in func_asts.items():
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        bucket = common.bucket_of(rel, changed)
        sym = qual.split("::", 1)[1]
        seen_select_site: Set[Tuple[int, str]] = set()
        seen_dml_site: Set[Tuple[int, str, str]] = set()
        small_consts = mod_small_consts.get(rel, {})
        rel_enums = enum_classes_by_rel.get(rel, set())

        fn_nodes = _walk_fn_body(fn)
        loop_nodes: List[Tuple[ast.AST, str]] = []
        for n in fn_nodes:
            if isinstance(n, LOOP_TYPES):
                loop_nodes.append((n, type(n).__name__))
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "map" and len(n.args) >= 2:
                loop_nodes.append((n, "map"))

        for loop, lkind in loop_nodes:
            excl_reason = _classify_non_n1_loop(loop)
            if excl_reason is not None:
                excluded_loop_counts[excl_reason] += 1
                continue

            is_static = False
            if isinstance(loop, (ast.For, ast.AsyncFor)):
                is_static = _is_static_bounded_iter(loop.iter, small_consts, rel_enums, all_enum_names)
            elif isinstance(loop, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                is_static = all(
                    _is_static_bounded_iter(g.iter, small_consts, rel_enums, all_enum_names)
                    for g in loop.generators
                )
            elif lkind == "map":
                is_static = _is_static_bounded_iter(loop.args[1], small_consts, rel_enums, all_enum_names)

            is_chunked = _is_chunked_loop(loop)
            target_vars = _loop_target_vars(loop)
            dep_vars = _loop_body_local_deps(loop, target_vars)

            inner_nodes: List[ast.AST] = []
            if isinstance(loop, (ast.For, ast.AsyncFor, ast.While)):
                stack = list(loop.body)
            elif isinstance(loop, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
                stack = [loop.elt] + [cond for g in loop.generators for cond in g.ifs] + [g.iter for g in loop.generators[1:]]
            elif isinstance(loop, ast.DictComp):
                stack = [loop.key, loop.value] + [cond for g in loop.generators for cond in g.ifs] + [g.iter for g in loop.generators[1:]]
            else:
                stack = [loop]
            while stack:
                cur = stack.pop()
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                inner_nodes.append(cur)
                stack.extend(ast.iter_child_nodes(cur))

            inner_node_ids = {id(x) for x in inner_nodes}

            # 0-hop direct SQL (both READ and WRITE!)
            for sop in direct_sqls.get(qual, ()):
                if sop.is_batch or sop.is_executemany or sop.node_id not in inner_node_ids:
                    continue
                if sop.op == "READ":
                    if is_static:
                        select_bound_counts["static_bounded"] += 1
                        continue
                    if is_chunked:
                        select_bound_counts["chunked"] += 1
                        continue
                    if sop.in_memo_guard == "invariant":
                        select_bound_counts["memo_invariant"] += 1
                        continue
                    if sop.in_memo_guard == "preload":
                        select_bound_counts["guarded_preload"] += 1
                        guarded_preload_samples.append({"path": rel, "line": sop.line, "symbol": sym, "table": sop.table})
                        continue
                    key = (sop.line, sop.table)
                    if key in seen_select_site:
                        continue
                    seen_select_site.add(key)
                    bkind = "memo_per_key" if sop.in_memo_guard == "per_key" else "plain"
                    select_bound_counts[bkind] += 1
                    select_hits.append({
                        "rule": "v5_loop_select_n_plus_1",
                        "motif": "G",
                        "path": rel,
                        "line": sop.line,
                        "symbol": sym,
                        "bucket": bucket,
                        "hops": 0,
                        "table": sop.table,
                        "loop_kind": lkind,
                        "bound_kind": bkind,
                        "edge_certainty": "definite",
                        "tier": "high",
                        "chain": sym,
                        "detail": f"{lkind} 内直接执行非批量 SELECT 表 `{sop.table}` [bound={bkind}]",
                        "snippet": common.snippet_at(lines, sop.line),
                    })
                elif sop.op == "WRITE":
                    if is_static:
                        dml_bound_counts["static_bounded"] += 1
                        continue
                    if is_chunked:
                        dml_bound_counts["chunked"] += 1
                        continue
                    dkey = (sop.line, sop.table, sop.write_kind)
                    if dkey in seen_dml_site:
                        continue
                    seen_dml_site.add(dkey)
                    dml_bound_counts["plain"] += 1
                    dml_hits.append({
                        "rule": "v5_loop_dml_n_plus_1",
                        "motif": "G",
                        "path": rel,
                        "line": sop.line,
                        "symbol": sym,
                        "bucket": bucket,
                        "hops": 0,
                        "write_kind": sop.write_kind,
                        "table": sop.table,
                        "loop_kind": lkind,
                        "bound_kind": "plain",
                        "edge_certainty": "definite",
                        "tier": "high",
                        "chain": sym,
                        "detail": f"{lkind} 内直接逐行执行 `{sop.write_kind}` 表 `{sop.table}`（非 executemany / 非批量）",
                        "snippet": common.snippet_at(lines, sop.line),
                    })

            # Multi-hop calls inside loop (both SELECT and DML!)
            for sub in inner_nodes:
                if not isinstance(sub, (ast.Call, ast.Attribute)):
                    continue
                cand_edges = edges_by_span.get((qual, _node_span(sub)), ())
                if not cand_edges:
                    continue
                for edge in cand_edges:
                    # --- SELECT N+1 ---
                    sel_wits = _find_sql_witnesses(edge, dep_vars, qual, sub.lineno, "READ")
                    if sel_wits:
                        best = min(sel_wits, key=lambda w: (0 if w.certainty == "definite" else 1, w.hops, w.table))
                        if is_chunked:
                            bkind = "chunked"
                        elif is_static:
                            bkind = "static_bounded"
                        else:
                            local_mg = _local_memo_in_loop(loop, sub, dep_vars)
                            if local_mg == "memo_invariant" or best.guard_kind == "memo_invariant":
                                bkind = "memo_invariant"
                            elif best.guard_kind == "preload":
                                bkind = "guarded_preload"
                            elif local_mg == "memo_per_key" or best.guard_kind == "memo_per_key":
                                bkind = "memo_per_key"
                            else:
                                bkind = "plain"

                        key = (sub.lineno, best.table)
                        if key not in seen_select_site:
                            seen_select_site.add(key)
                            select_bound_counts[bkind] += 1
                            if bkind == "guarded_preload":
                                guarded_preload_samples.append({
                                    "path": rel, "line": sub.lineno, "symbol": sym, "table": best.table,
                                    "chain": " -> ".join(c.split("::", 1)[1] for c in best.chain),
                                })
                            elif bkind not in ("chunked", "static_bounded", "memo_invariant"):
                                chain_str = " -> ".join(c.split("::", 1)[1] for c in best.chain)
                                select_hits.append({
                                    "rule": "v5_loop_select_n_plus_1",
                                    "motif": "G",
                                    "path": rel,
                                    "line": sub.lineno,
                                    "symbol": sym,
                                    "bucket": bucket,
                                    "hops": best.hops,
                                    "table": best.table,
                                    "loop_kind": lkind,
                                    "bound_kind": bkind,
                                    "edge_certainty": best.certainty,
                                    "tier": "high" if best.certainty == "definite" else "medium",
                                    "chain": chain_str,
                                    "detail": (
                                        f"{lkind} 内 {best.hops} 跳可达非批量 SELECT 表 `{best.table}` "
                                        f"[bound={bkind}, certainty={best.certainty}]: {chain_str}"
                                    ),
                                    "snippet": common.snippet_at(lines, sub.lineno),
                                })

                    # --- DML N+1 (NEW Motif G) ---
                    dml_wits = _find_sql_witnesses(edge, dep_vars, qual, sub.lineno, "WRITE")
                    if dml_wits:
                        best_w = min(dml_wits, key=lambda w: (0 if w.certainty == "definite" else 1, w.hops, w.table))
                        if is_chunked:
                            wbkind = "chunked"
                        elif is_static:
                            wbkind = "static_bounded"
                        elif best_w.guard_kind == "memo_invariant":
                            wbkind = "memo_invariant"
                        elif best_w.guard_kind == "preload":
                            wbkind = "guarded_preload"
                        else:
                            wbkind = "plain"

                        dkey = (sub.lineno, best_w.table, best_w.write_kind)
                        if dkey not in seen_dml_site:
                            seen_dml_site.add(dkey)
                            dml_bound_counts[wbkind] += 1
                            if wbkind not in ("chunked", "static_bounded", "memo_invariant", "guarded_preload"):
                                chain_str = " -> ".join(c.split("::", 1)[1] for c in best_w.chain)
                                dml_hits.append({
                                    "rule": "v5_loop_dml_n_plus_1",
                                    "motif": "G",
                                    "path": rel,
                                    "line": sub.lineno,
                                    "symbol": sym,
                                    "bucket": bucket,
                                    "hops": best_w.hops,
                                    "write_kind": best_w.write_kind,
                                    "table": best_w.table,
                                    "loop_kind": lkind,
                                    "bound_kind": wbkind,
                                    "edge_certainty": best_w.certainty,
                                    "tier": "high" if best_w.certainty == "definite" else "medium",
                                    "chain": chain_str,
                                    "detail": (
                                        f"{lkind} 内 {best_w.hops} 跳逐行执行 `{best_w.write_kind}` 表 `{best_w.table}` "
                                        f"[certainty={best_w.certainty}]: {chain_str}"
                                    ),
                                    "snippet": common.snippet_at(lines, sub.lineno),
                                })

    stats = {
        "select_n1_by_bound_kind": dict(select_bound_counts),
        "dml_n1_by_bound_kind": dict(dml_bound_counts),
        "excluded_loops_by_reason": dict(excluded_loop_counts),
        "guarded_preload_excluded_count": len(guarded_preload_samples),
        "guarded_preload_excluded_samples": guarded_preload_samples[:15],
        "pruned_by_path_condition_count": len(pruned_records),
        "pruned_by_path_condition_samples": pruned_records,
    }
    return select_hits, dml_hits, stats


# ---------------------------------------------------------------------------
# 11. NEW V5 Rule C1: `v5_float_drift_threshold` + Live Differential Oracle
# ---------------------------------------------------------------------------

def _run_day_policy_differential_oracle() -> Dict[str, Any]:
    """Programmatically test `core.services.scheduler.calendar.day_policy._dated_period_windows`
    via real `OperatorShiftCalendar.apply_policy` / `admit_periods` / `CalendarEngine.period_facts_for_json`
    (with matching `periods_json` and `offsets`, NEVER contradictory `periods_json='[]'`)
    against an exact `Fraction` reference implementation on `(2026-10-01, 08:00-11:40 / 13:00-17:20 / 18:00-20:00, 8h)`.
    """
    d_str = "2026-10-01"
    shift_facts = admit_periods([
        {"start": "08:00", "end": "11:40", "day_offset": 0},
        {"start": "13:00", "end": "17:20", "day_offset": 0},
        {"start": "18:00", "end": "20:00", "day_offset": 0},
    ])
    periods_json = shift_facts.periods_json
    offsets = shift_facts.offsets
    work_minutes = 480
    hours = work_minutes / 60

    # Construct real global policy (8h work day) and apply real 3-segment operator shift through OperatorShiftCalendar!
    global_facts = admit_periods([{"start": "08:00", "end": "16:00", "day_offset": 0}])
    global_policy = DayPolicy(
        date_str=d_str,
        day_type="work",
        work_minutes=work_minutes,
        efficiency=1.0,
        allow_normal="yes",
        allow_urgent="yes",
        periods_json=global_facts.periods_json,
        _period_offsets=global_facts.offsets,
    )
    shift_cal = OperatorShiftCalendar(
        operator_profiles=[{"operator_id": 1, "shift_profile_id": 10}],
        shift_profiles=[{"profile_id": 10, "anchor_date": d_str, "cycle_days": 1, "status": "active"}],
        shift_patterns=[{"profile_id": 10, "day_offset": 0, "periods_json": periods_json, "is_rest": 0}],
    )
    policy = shift_cal.apply_policy(global_policy, 1, prepare_periods=CalendarEngine().period_facts_for_json)

    _dated_period_windows.cache_clear()
    actual = policy.work_windows()

    # Exact Fraction reference implementation
    base = datetime.combine(date.fromisoformat(d_str), dt_time.min)
    rem_exact = Fraction(int(hours))
    exact_windows: List[Tuple[datetime, datetime]] = []
    for lo, hi in offsets:
        if rem_exact <= 0:
            break
        s = base + timedelta(minutes=lo)
        e = base + timedelta(minutes=hi)
        cap_us = int(rem_exact * 3600 * 1_000_000)
        e = min(e, s + timedelta(microseconds=cap_us))
        exact_windows.append((s, e))
        rem_exact -= Fraction(int((e - s).total_seconds()), 3600)

    # Trace exact float residue step-by-step (demonstrating why float division by 3600 fails!)
    rem_float: float = float(hours)
    for lo, hi in offsets[:2]:
        s = base + timedelta(minutes=lo)
        e = base + timedelta(minutes=hi)
        rem_float -= (e - s).total_seconds() / 3600

    zero_len_windows = [(s.isoformat(), e.isoformat()) for s, e in actual if s == e]
    return {
        "target": "core/services/scheduler/calendar/day_policy.py::_dated_period_windows",
        "construction_path": "OperatorShiftCalendar.apply_policy -> DayPolicy (matching periods_json & offsets)",
        "input": {"date_str": d_str, "periods_json": periods_json, "offsets": [list(p) for p in offsets], "hours": hours},
        "reproduced": actual != tuple(exact_windows),
        "float_residue_after_2_shifts": rem_float,
        "float_residue_sci": f"{rem_float:.2e}",
        "actual_windows": [(s.isoformat(), e.isoformat()) for s, e in actual],
        "exact_fraction_windows": [(s.isoformat(), e.isoformat()) for s, e in exact_windows],
        "spurious_zero_length_windows": zero_len_windows,
        "day_policy_window_end_actual": policy.work_window()[1].isoformat(),
        "day_policy_window_end_expected": exact_windows[-1][1].isoformat(),
    }


def run_v5_float_drift_threshold(
    func_asts: Dict[str, Tuple[ast.AST, str, List[str]]],
    changed: Set[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """NEW V5 Rule (`v5_float_drift_threshold`, Motif O/M):
    Inside a loop, detect a loop-carried numeric accumulator (initialized BEFORE the loop and NOT reset
    each iteration) updated via `.total_seconds() / <non-power-of-two divisor>` (e.g. 3600 or 60)
    paired with a zero-threshold comparison (`<= 0`, `< 0`, `> 0`, `== 0`) on that accumulator.
    """
    oracle = _run_day_policy_differential_oracle()
    hits: List[Dict[str, Any]] = []

    def _is_power_of_two(val: float) -> bool:
        if val <= 0 or not float(val).is_integer():
            return False
        iv = int(val)
        return (iv & (iv - 1)) == 0

    _EXACT_CONVERT_CALLS = frozenset({"int", "round", "floor", "ceil", "timedelta", "Decimal", "Fraction"})

    def _has_total_seconds_div_non_pow2(expr: ast.AST) -> Optional[float]:
        # Ignore expressions wrapped in exact/integer/timedelta conversions (e.g. `int(dt.total_seconds() / 60)`, `timedelta(...)`)
        if isinstance(expr, ast.Call):
            tail = _attr_chain(expr.func).split(".")[-1]
            if tail in _EXACT_CONVERT_CALLS:
                return None
        for sub in ast.walk(expr):
            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Div):
                # Skip if this division is directly wrapped inside int/round/floor/ceil/timedelta/Decimal/Fraction
                p = getattr(sub, "_parent", None)
                wrapped_exact = False
                while p is not None and p is not expr:
                    if isinstance(p, ast.Call) and _attr_chain(p.func).split(".")[-1] in _EXACT_CONVERT_CALLS:
                        wrapped_exact = True
                        break
                    p = getattr(p, "_parent", None)
                if wrapped_exact:
                    continue
                if isinstance(sub.right, ast.Constant) and isinstance(sub.right.value, (int, float)) and sub.right.value > 1:
                    dval = float(sub.right.value)
                    if _is_power_of_two(dval):
                        continue
                    for inner in ast.walk(sub.left):
                        if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute) and inner.func.attr == "total_seconds":
                            return dval
        return None

    def _stmts_contain_continue(stmts: Sequence[ast.stmt]) -> bool:
        for st in stmts:
            stack: List[ast.AST] = [st]
            while stack:
                cur = stack.pop()
                if isinstance(cur, (ast.For, ast.AsyncFor, ast.While, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if isinstance(cur, ast.Continue):
                    return True
                stack.extend(ast.iter_child_nodes(cur))
        return False

    def _is_fresh_assign_to(st: ast.stmt, var: str) -> bool:
        if isinstance(st, ast.Assign):
            for t in st.targets:
                if isinstance(t, ast.Name) and t.id == var:
                    rhs_names = {n.id for n in ast.walk(st.value) if isinstance(n, ast.Name)}
                    if var not in rhs_names:
                        return True
        elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.target.id == var and st.value is not None:
            rhs_names = {n.id for n in ast.walk(st.value) if isinstance(n, ast.Name)}
            if var not in rhs_names:
                return True
        return False

    def _is_reset_each_iteration(loop: ast.AST, var: str, update_lineno: int) -> bool:
        """Return True if `var` is unconditionally overwritten with a fresh value (not referencing `var`):
        - either as the loop's own target (`for var in ...`),
        - or at top-level of the loop body BEFORE `update_lineno`,
        - or unconditionally at loop TAIL (after `update_lineno`, with no intervening `continue` skipping the reset).
        """
        if isinstance(loop, (ast.For, ast.AsyncFor)):
            if var in _target_names(loop.target):
                return True
        body = list(getattr(loop, "body", ()))
        # 1. Head reset before update_lineno
        for st in body:
            if getattr(st, "lineno", 0) >= update_lineno:
                break
            if _is_fresh_assign_to(st, var):
                return True
        # 2. Tail reset after update_lineno (unconditional top-level reset, no `continue` skipping it)
        after_update_stmts: List[ast.stmt] = []
        for st in body:
            end_ln = getattr(st, "end_lineno", None) or getattr(st, "lineno", 0)
            st_ln = getattr(st, "lineno", 0)
            if st_ln <= update_lineno <= end_ln:
                # Statement containing the update; check if it has `continue`
                if _stmts_contain_continue([st]):
                    return False
                continue
            if st_ln > update_lineno:
                if _is_fresh_assign_to(st, var):
                    # No `continue` between update and this tail reset -> unconditionally reset before next iter!
                    if not _stmts_contain_continue(after_update_stmts):
                        return True
                after_update_stmts.append(st)
        return False

    def _is_converted_to_exact_in_loop(loop: ast.AST, var: str) -> bool:
        """Return True if `var` is converted to `int`/`timedelta`/`Decimal`/`Fraction` inside the loop."""
        stack: List[ast.AST] = list(getattr(loop, "body", ()))
        while stack:
            cur = stack.pop()
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(cur, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == var for t in cur.targets):
                    if isinstance(cur.value, ast.Call) and _attr_chain(cur.value.func).split(".")[-1] in _EXACT_CONVERT_CALLS:
                        return True
            elif isinstance(cur, ast.AnnAssign) and isinstance(cur.target, ast.Name) and cur.target.id == var and cur.value is not None:
                if isinstance(cur.value, ast.Call) and _attr_chain(cur.value.func).split(".")[-1] in _EXACT_CONVERT_CALLS:
                    return True
            stack.extend(ast.iter_child_nodes(cur))
        return False

    def _iter_loop_own_nodes_unshadowed(loop: ast.AST, shadowed_check_var: Optional[str] = None) -> List[Tuple[ast.AST, Set[str]]]:
        """Walk `loop.body` without descending into nested functions/classes/lambdas, tracking inner shadowed names."""
        out: List[Tuple[ast.AST, Set[str]]] = []

        def _visit(node: ast.AST, shadowed: Set[str]) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                return
            out.append((node, shadowed))
            if isinstance(node, (ast.For, ast.AsyncFor)) and node is not loop:
                inner_shadow = shadowed | _target_names(node.target)
                _visit(node.iter, shadowed)
                for st in node.body:
                    _visit(st, inner_shadow)
                for st in node.orelse:
                    _visit(st, shadowed)
                return
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                comp_shadow = set(shadowed)
                for gen in node.generators:
                    _visit(gen.iter, comp_shadow)
                    comp_shadow |= _target_names(gen.target)
                    for if_e in gen.ifs:
                        _visit(if_e, comp_shadow)
                if isinstance(node, ast.DictComp):
                    _visit(node.key, comp_shadow)
                    _visit(node.value, comp_shadow)
                else:
                    _visit(node.elt, comp_shadow)
                return
            for ch in ast.iter_child_nodes(node):
                _visit(ch, shadowed)

        for st in getattr(loop, "body", ()):
            _visit(st, set())
        return out

    def _is_bound_before_loop(fn: ast.AST, loop_lineno: int, var: str) -> bool:
        """Check that `var` is initialized as a parameter or assigned BEFORE the loop starts."""
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = {a.arg for a in (*getattr(fn.args, "posonlyargs", []), *fn.args.args, *fn.args.kwonlyargs)}
            if var in params:
                return True
        for st in _walk_fn_body(fn):
            ln = getattr(st, "lineno", 0)
            if ln >= loop_lineno:
                continue
            if isinstance(st, ast.Assign):
                for t in st.targets:
                    if isinstance(t, ast.Name) and t.id == var:
                        return True
                    if isinstance(t, ast.Tuple):
                        if any(isinstance(e, ast.Name) and e.id == var for e in t.elts):
                            return True
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.target.id == var:
                return True
        return False

    def _find_zero_compare_line(loop: ast.AST, var: str) -> Optional[Tuple[int, str]]:
        op_labels = {ast.LtE: "<=", ast.Lt: "<", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!="}
        # Also inspect `while` test condition!
        candidates: List[Tuple[ast.AST, Set[str]]] = []
        if isinstance(loop, ast.While):
            for ch in ast.walk(loop.test):
                candidates.append((ch, set()))
        candidates.extend(_iter_loop_own_nodes_unshadowed(loop))
        for sub, shadowed in candidates:
            if var in shadowed:
                continue
            if isinstance(sub, ast.Compare) and len(sub.ops) == 1 and len(sub.comparators) == 1:
                op = sub.ops[0]
                if type(op) not in op_labels:
                    continue
                lhs, rhs = sub.left, sub.comparators[0]
                if isinstance(lhs, ast.Name) and lhs.id == var and isinstance(rhs, ast.Constant) and rhs.value == 0:
                    return sub.lineno, f"{var} {op_labels[type(op)]} 0"
                if isinstance(rhs, ast.Name) and rhs.id == var and isinstance(lhs, ast.Constant) and lhs.value == 0:
                    return sub.lineno, f"0 {op_labels[type(op)]} {var}"
        return None

    for qual, (fn, rel, lines) in func_asts.items():
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        sym = qual.split("::", 1)[1]
        bucket = common.bucket_of(rel, changed)
        seen_lines: Set[int] = set()

        for node in _walk_fn_body(fn):
            if not isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                continue
            for sub, shadowed in _iter_loop_own_nodes_unshadowed(node):
                acc_var: Optional[str] = None
                divisor: Optional[float] = None
                ln = getattr(sub, "lineno", 0)
                if isinstance(sub, ast.AugAssign) and isinstance(sub.op, (ast.Sub, ast.Add)) and isinstance(sub.target, ast.Name):
                    divisor = _has_total_seconds_div_non_pow2(sub.value)
                    if divisor is not None:
                        acc_var = sub.target.id
                elif isinstance(sub, ast.Assign) and len(sub.targets) == 1 and isinstance(sub.targets[0], ast.Name):
                    if isinstance(sub.value, ast.BinOp) and isinstance(sub.value.op, (ast.Sub, ast.Add)):
                        if isinstance(sub.value.left, ast.Name) and sub.value.left.id == sub.targets[0].id:
                            divisor = _has_total_seconds_div_non_pow2(sub.value.right)
                            if divisor is not None:
                                acc_var = sub.targets[0].id
                if acc_var is None or ln in seen_lines:
                    continue
                if acc_var in shadowed:
                    continue
                # Must actually persist across loop iterations (bound before loop, NOT reset at head or tail,
                # and NOT converted to int/timedelta inside loop!)
                if not _is_bound_before_loop(fn, node.lineno, acc_var):
                    continue
                if _is_reset_each_iteration(node, acc_var, ln):
                    continue
                if _is_converted_to_exact_in_loop(node, acc_var):
                    continue
                cmp_info = _find_zero_compare_line(node, acc_var)
                if cmp_info is None:
                    continue
                seen_lines.add(ln)
                cmp_line, cmp_expr = cmp_info
                hit: Dict[str, Any] = {
                    "rule": "v5_float_drift_threshold",
                    "motif": "O",
                    "tier": "high",
                    "path": rel,
                    "line": ln,
                    "compare_line": cmp_line,
                    "symbol": sym,
                    "bucket": bucket,
                    "accumulator": acc_var,
                    "divisor": divisor,
                    "threshold_expr": cmp_expr,
                    "detail": (
                        f"浮点累减漂移阈值 Bug: 跨迭代累加器 `{acc_var}` 经 `.total_seconds() / {divisor:g}` 累减（L{ln}），"
                        f"并做零阈值比较 `{cmp_expr}`（L{cmp_line}）；非 2 的幂分母（如 3600/60）会产生 ~1e-16 残留"
                    ),
                    "snippet": common.snippet_at(lines, ln),
                }
                if rel == "core/services/scheduler/calendar/day_policy.py" and sym == "_dated_period_windows":
                    hit["differential_oracle_witness"] = oracle
                hits.append(hit)

    return hits, {"differential_oracle": oracle}


# ---------------------------------------------------------------------------
# 12. NEW V5 Rule C2: `v5_eager_default_call` (Motif E)
# ---------------------------------------------------------------------------

TRIVIAL_EAGER_DEFAULT_BUILTINS = frozenset({
    "list", "dict", "set", "tuple", "frozenset", "str", "int", "float", "bool",
    "bytes", "len", "min", "max", "abs", "round", "Decimal", "Path", "object",
})


def run_v5_eager_default_call(
    func_asts: Dict[str, Tuple[ast.AST, str, List[str]]],
    changed: Set[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """NEW V5 Rule (`v5_eager_default_call`, Motif E):
    Detect `<obj>.get(k, Call(...))`, `<obj>.setdefault(k, Call(...))`, `<obj>.pop(k, Call(...))`
    where the default expression is a non-trivial function/constructor call.
    Excludes trivial built-ins, nested `.get(...)` lookups, and single-shot lambda `bound.setdefault("k", ...)`.
    """
    hits: List[Dict[str, Any]] = []
    excluded_counts: Counter = Counter()
    total_candidates = 0

    def _is_inside_lambda_body(node: ast.AST) -> bool:
        cur = getattr(node, "_parent", None)
        while cur is not None:
            if isinstance(cur, ast.Lambda):
                return True
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return False
            cur = getattr(cur, "_parent", None)
        return False

    def _is_inside_loop(node: ast.AST) -> bool:
        cur = getattr(node, "_parent", None)
        while cur is not None:
            if isinstance(cur, (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp)):
                return True
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return False
            cur = getattr(cur, "_parent", None)
        return False

    for qual, (fn, rel, lines) in func_asts.items():
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        sym = qual.split("::", 1)[1]
        bucket = common.bucket_of(rel, changed)

        for n in _walk_fn_body(fn):
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
                continue
            if n.func.attr not in ("get", "setdefault", "pop"):
                continue
            if len(n.args) < 2 or not isinstance(n.args[1], ast.Call):
                continue

            total_candidates += 1
            dft_call = n.args[1]
            dft_chain = _attr_chain(dft_call.func)
            dft_tail = dft_chain.split(".")[-1] if dft_chain else ""

            # Exclude trivial empty/scalar builtins
            if isinstance(dft_call.func, ast.Name) and dft_call.func.id in TRIVIAL_EAGER_DEFAULT_BUILTINS:
                excluded_counts["trivial_builtin"] += 1
                continue
            # Exclude nested `.get(...)` O(1) dict fallback lookups (e.g. `fields.get("k", raw.get("k", "d"))`)
            if isinstance(dft_call.func, ast.Attribute) and dft_call.func.attr == "get":
                excluded_counts["nested_dict_get"] += 1
                continue
            # Exclude single-shot lambda assignment idiom: `lambda ...: bound.setdefault("snapshot", ...)`
            if n.func.attr == "setdefault" and _is_inside_lambda_body(n) and _const_str(n.args[0]) is not None:
                excluded_counts["lambda_oneshot_setdefault"] += 1
                continue

            in_loop = _is_inside_loop(n)
            is_hot_runtime = rel.startswith(("core/algorithm_runtime/", "core/algorithms/"))
            hits.append({
                "rule": "v5_eager_default_call",
                "motif": "E",
                "tier": "high" if (is_hot_runtime or in_loop) else "medium",
                "path": rel,
                "line": n.lineno,
                "symbol": sym,
                "bucket": bucket,
                "dict_method": n.func.attr,
                "default_callee": dft_chain or dft_tail or "call",
                "in_loop": in_loop,
                "is_hot_runtime": is_hot_runtime,
                "detail": (
                    f"急切求值默认参数: `.{n.func.attr}(..., {dft_chain or dft_tail}(...))` 在键已存在时仍每次先调用构造/计算后丢弃"
                ),
                "snippet": common.snippet_at(lines, n.lineno),
            })

    stats = {
        "total_call_default_candidates": total_candidates,
        "flagged": len(hits),
        "excluded_by_reason": dict(excluded_counts),
    }
    return hits, stats


# ---------------------------------------------------------------------------
# 13. NEW V5 Rule C3: `v5_lru_cache_on_method` (Motif H, zero-baseline)
# ---------------------------------------------------------------------------

def _eval_const_int(expr: ast.expr) -> Optional[int]:
    """Evaluate integer constant including unary +/- (e.g. `-1`, `+0`)."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, int):
        return int(expr.value)
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.USub):
        inner = _eval_const_int(expr.operand)
        return -inner if inner is not None else None
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.UAdd):
        return _eval_const_int(expr.operand)
    return None


def _resolve_functools_cache_bindings(tree: ast.Module) -> Tuple[Set[str], Set[str]]:
    """Resolve ONLY module-level (top-level / top-level control flow, NEVER function-local!) bindings
    for `functools` modules and `functools.lru_cache`/`functools.cache` functions, excluding shadowed names.
    """
    env: Dict[str, str] = {}

    def _apply_stmts(stmts: Sequence[ast.stmt], cur_env: Dict[str, str]) -> None:
        for st in stmts:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                cur_env[st.name] = "shadowed"
                continue
            if isinstance(st, ast.Import):
                for al in st.names:
                    bname = al.asname or al.name.split(".")[0]
                    if al.name == "functools" and al.asname is not None:
                        cur_env[bname] = "functools_mod"
                    elif al.name == "functools":
                        cur_env["functools"] = "functools_mod"
                    else:
                        cur_env[bname] = "shadowed"
            elif isinstance(st, ast.ImportFrom):
                if st.module == "functools" and st.level == 0:
                    for al in st.names:
                        if al.name == "*":
                            continue
                        bname = al.asname or al.name
                        if al.name in ("lru_cache", "cache"):
                            cur_env[bname] = "functools_cache"
                        else:
                            cur_env[bname] = "shadowed"
                else:
                    for al in st.names:
                        if al.name != "*":
                            cur_env[al.asname or al.name] = "shadowed"
            elif isinstance(st, ast.Assign):
                for t in st.targets:
                    for nm in _target_names(t):
                        cur_env[nm] = "shadowed"
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
                cur_env[st.target.id] = "shadowed"
            elif isinstance(st, ast.If):
                e1 = dict(cur_env)
                e2 = dict(cur_env)
                _apply_stmts(st.body, e1)
                _apply_stmts(st.orelse, e2)
                for k in set(e1) | set(e2):
                    v1, v2 = e1.get(k), e2.get(k)
                    if v1 == v2 and v1 is not None:
                        cur_env[k] = v1
                    elif v1 == "shadowed" or v2 == "shadowed":
                        cur_env[k] = "shadowed"
                    elif v1 is not None and v2 is None:
                        cur_env[k] = v1
                    elif v2 is not None and v1 is None:
                        cur_env[k] = v2
                    else:
                        cur_env[k] = "shadowed"
            elif isinstance(st, ast.Try):
                e_body = dict(cur_env)
                _apply_stmts(st.body, e_body)
                for h in st.handlers:
                    eh = dict(cur_env)
                    _apply_stmts(h.body, eh)
                    for k, v in eh.items():
                        if e_body.get(k) != v:
                            e_body[k] = "shadowed" if (e_body.get(k) is not None) else v
                cur_env.clear()
                cur_env.update(e_body)
                if st.orelse:
                    _apply_stmts(st.orelse, cur_env)
                if st.finalbody:
                    _apply_stmts(st.finalbody, cur_env)

    _apply_stmts(tree.body, env)
    ft_mods = {k for k, v in env.items() if v == "functools_mod"}
    direct_caches = {k for k, v in env.items() if v == "functools_cache"}
    return ft_mods, direct_caches


def _decorator_is_functools_cache_nonzero(
    deco: ast.expr,
    functools_mod_aliases: Set[str],
    direct_cache_aliases: Set[str],
) -> Optional[str]:
    """Return resolved decorator label if `deco` is a real `functools.lru_cache`/`functools.cache`
    with positive/unbounded cache size (excludes `custom.cache`, shadowed names, `maxsize=0`,
    and ANY negative integer `maxsize` such as `maxsize=-1`, which Python treats identically to `maxsize=0`!).
    """
    is_call = isinstance(deco, ast.Call)
    target = deco.func if is_call else deco
    chain = _attr_chain(target)
    resolved: Optional[str] = None
    if isinstance(target, ast.Name) and target.id in direct_cache_aliases:
        resolved = f"functools.{target.id}"
    elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
        if target.value.id in functools_mod_aliases and target.attr in ("lru_cache", "cache"):
            resolved = f"functools.{target.attr}"
    if resolved is None:
        return None
    # Check maxsize <= 0 (both 0 and any negative integer e.g. -1 disable caching in Python functools.lru_cache!)
    if is_call:
        if deco.args:
            pos0 = _eval_const_int(deco.args[0])
            if pos0 is not None and pos0 <= 0:
                return None
        for kw in deco.keywords:
            if kw.arg == "maxsize":
                kw_val = _eval_const_int(kw.value)
                if kw_val is not None and kw_val <= 0:
                    return None
    return chain or resolved


def run_v5_lru_cache_on_method(
    trees: Dict[str, Tuple[ast.Module, List[str]]],
    changed: Set[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """NEW V5 Rule (`v5_lru_cache_on_method`, Motif H, zero-baseline, gate-ready):
    Lexically resolves `functools.lru_cache` / `functools.cache` bindings at the decorator's ACTUAL
    evaluation scope (never treats function-local imports as module-global, skips shadowed/unproven
    decorator names), treats negative integer `maxsize` identically to `maxsize=0` (uncached),
    and traverses methods inside `if`/`else`/`try`/`with` compound blocks directly inside a class body.
    """
    hits: List[Dict[str, Any]] = []
    total_lru_decorated = 0
    module_level_lru = 0
    static_or_cls_lru = 0
    ignored_maxsize_zero_or_custom = 0

    def _update_env_for_import(st: ast.stmt, env: Dict[str, str]) -> None:
        if isinstance(st, ast.Import):
            for al in st.names:
                bname = al.asname or al.name.split(".")[0]
                if al.name == "functools":
                    env[bname] = "functools_mod"
                else:
                    env[bname] = "shadowed"
        elif isinstance(st, ast.ImportFrom):
            if st.module == "functools" and st.level == 0:
                for al in st.names:
                    if al.name == "*":
                        continue
                    bname = al.asname or al.name
                    if al.name in ("lru_cache", "cache"):
                        env[bname] = "functools_cache"
                    else:
                        env[bname] = "shadowed"
            else:
                for al in st.names:
                    if al.name != "*":
                        env[al.asname or al.name] = "shadowed"

    def _check_func_decorators(
        fn_node: ast.AST,
        eval_env: Dict[str, str],
        enclosing_cls: Optional[ast.ClassDef],
        rel: str,
        lines: List[str],
        bucket: str,
    ) -> None:
        nonlocal total_lru_decorated, module_level_lru, static_or_cls_lru, ignored_maxsize_zero_or_custom
        assert isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ft_mods = {k for k, v in eval_env.items() if v == "functools_mod"}
        direct_caches = {k for k, v in eval_env.items() if v == "functools_cache"}
        matched_decos: List[str] = []
        for d in fn_node.decorator_list:
            res = _decorator_is_functools_cache_nonzero(d, ft_mods, direct_caches)
            if res is not None:
                matched_decos.append(res)
            else:
                ch = _attr_chain(d.func if isinstance(d, ast.Call) else d)
                if ch.endswith(("lru_cache", ".cache")) or ch == "cache":
                    ignored_maxsize_zero_or_custom += 1
        if not matched_decos:
            return
        total_lru_decorated += 1
        if enclosing_cls is None:
            module_level_lru += 1
            return
        decos = [_attr_chain(d.func if isinstance(d, ast.Call) else d) for d in fn_node.decorator_list]
        if any(d.endswith(("staticmethod", "classmethod")) for d in decos):
            static_or_cls_lru += 1
            return
        hits.append({
            "rule": "v5_lru_cache_on_method",
            "motif": "H",
            "tier": "high",
            "gate_eligible": True,
            "path": rel,
            "line": fn_node.lineno,
            "symbol": f"{enclosing_cls.name}.{fn_node.name}",
            "bucket": bucket,
            "decorator": matched_decos[0],
            "detail": f"实例方法 `{enclosing_cls.name}.{fn_node.name}` 挂 `@{matched_decos[0]}`（作用域实证为 functools 缓存且 maxsize>0/None）会保留 `self` 引用",
            "snippet": common.snippet_at(lines, fn_node.lineno),
        })

    def _visit_block(
        stmts: Sequence[ast.stmt],
        env: Dict[str, str],
        enclosing_cls: Optional[ast.ClassDef],
        rel: str,
        lines: List[str],
        bucket: str,
    ) -> Dict[str, str]:
        cur = dict(env)
        for st in stmts:
            if isinstance(st, (ast.Import, ast.ImportFrom)):
                _update_env_for_import(st, cur)
            elif isinstance(st, ast.Assign):
                for t in st.targets:
                    for nm in _target_names(t):
                        cur[nm] = "shadowed"
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
                cur[st.target.id] = "shadowed"
            elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # Evaluate decorators in the CURRENT lexical scope `cur` BEFORE binding st.name!
                _check_func_decorators(st, cur, enclosing_cls, rel, lines, bucket)
                cur[st.name] = "shadowed"
                # Visit function body in a fresh child scope (NEVER leaking local imports back to `cur`!)
                fn_env = dict(cur)
                for a in (*getattr(st.args, "posonlyargs", []), *st.args.args, *st.args.kwonlyargs):
                    fn_env[a.arg] = "shadowed"
                if st.args.vararg:
                    fn_env[st.args.vararg.arg] = "shadowed"
                if st.args.kwarg:
                    fn_env[st.args.kwarg.arg] = "shadowed"
                _visit_block(st.body, fn_env, None, rel, lines, bucket)
            elif isinstance(st, ast.ClassDef):
                cur[st.name] = "shadowed"
                # Class body executes in its own namespace inheriting outer lexical `cur`
                cls_env = dict(cur)
                _visit_block(st.body, cls_env, st, rel, lines, bucket)
            elif isinstance(st, ast.If):
                e1 = _visit_block(st.body, cur, enclosing_cls, rel, lines, bucket)
                e2 = _visit_block(st.orelse, cur, enclosing_cls, rel, lines, bucket) if st.orelse else dict(cur)
                merged: Dict[str, str] = {}
                for k in set(e1) | set(e2):
                    v1, v2 = e1.get(k), e2.get(k)
                    if v1 == v2 and v1 is not None:
                        merged[k] = v1
                    elif v1 == "shadowed" or v2 == "shadowed":
                        merged[k] = "shadowed"
                    elif v1 is not None and v2 is None:
                        merged[k] = v1
                    elif v2 is not None and v1 is None:
                        merged[k] = v2
                    else:
                        merged[k] = "shadowed"
                cur = merged
            elif isinstance(st, ast.Try):
                e_body = _visit_block(st.body, cur, enclosing_cls, rel, lines, bucket)
                merged = dict(e_body)
                for h in st.handlers:
                    eh_in = dict(cur)
                    if h.name:
                        eh_in[h.name] = "shadowed"
                    eh = _visit_block(h.body, eh_in, enclosing_cls, rel, lines, bucket)
                    for k, v in eh.items():
                        if merged.get(k) != v:
                            merged[k] = "shadowed" if merged.get(k) is not None else v
                cur = merged
                if st.orelse:
                    cur = _visit_block(st.orelse, cur, enclosing_cls, rel, lines, bucket)
                if st.finalbody:
                    cur = _visit_block(st.finalbody, cur, enclosing_cls, rel, lines, bucket)
            elif isinstance(st, (ast.With, ast.AsyncWith)):
                w_env = dict(cur)
                for it in st.items:
                    if it.optional_vars is not None:
                        for nm in _target_names(it.optional_vars):
                            w_env[nm] = "shadowed"
                cur = _visit_block(st.body, w_env, enclosing_cls, rel, lines, bucket)
            elif isinstance(st, (ast.For, ast.AsyncFor)):
                f_env = dict(cur)
                for nm in _target_names(st.target):
                    f_env[nm] = "shadowed"
                _visit_block(st.body, f_env, enclosing_cls, rel, lines, bucket)
                if st.orelse:
                    _visit_block(st.orelse, cur, enclosing_cls, rel, lines, bucket)
                cur = f_env
            elif isinstance(st, ast.While):
                _visit_block(st.body, cur, enclosing_cls, rel, lines, bucket)
                if st.orelse:
                    _visit_block(st.orelse, cur, enclosing_cls, rel, lines, bucket)
        return cur

    for rel, (tree, lines) in sorted(trees.items()):
        bucket = common.bucket_of(rel, changed)
        _visit_block(tree.body, {}, None, rel, lines, bucket)

    stats = {
        "gate_eligible": True,
        "total_lru_or_cache_decorated": total_lru_decorated,
        "module_level_safe": module_level_lru,
        "static_or_classmethod_safe": static_or_cls_lru,
        "ignored_maxsize_zero_or_custom": ignored_maxsize_zero_or_custom,
        "instance_method_violations": len(hits),
    }
    return hits, stats


# ---------------------------------------------------------------------------
# 14. RETIRED FROM FAST-GATE: `v5_cached_exc_naked_reraise` (Persistent Container Only)
# ---------------------------------------------------------------------------

def run_v5_cached_exc_naked_reraise(
    func_asts: Dict[str, Tuple[ast.AST, str, List[str]]],
    changed: Set[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """RETIRED FROM FAST-GATE (`v5_cached_exc_naked_reraise`, informational only):
    Only emits when an exception is retrieved from a cross-call persistent container (e.g. `self._cache[k]`,
    module global dict, closure dict, or caller-passed cache dict) — NEVER a function-local newly created
    dict (`errors = {}` not stored on `self`/global/nonlocal) and NEVER single-shot attributes cleared to `None`.
    """
    hits: List[Dict[str, Any]] = []
    safe_with_tb_none: List[Dict[str, Any]] = []

    # Collect any attribute name reset to `None` anywhere in the codebase (e.g. `self.last_decode_skip = None`)
    reset_to_none_attrs: Set[str] = set()
    for _qual, (fn, _rel, _lines) in func_asts.items():
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for n in _walk_fn_body(fn):
            if isinstance(n, ast.Assign) and _is_const_none(n.value):
                for t in n.targets:
                    if isinstance(t, ast.Attribute):
                        reset_to_none_attrs.add(t.attr)
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Attribute) and _is_const_none(n.value):
                reset_to_none_attrs.add(n.target.attr)

    def _is_fresh_local_container_expr(expr: Optional[ast.expr]) -> bool:
        if expr is None:
            return False
        if isinstance(expr, (ast.Dict, ast.DictComp, ast.List, ast.ListComp)):
            return True
        if isinstance(expr, ast.Call):
            tail = _attr_chain(expr.func).split(".")[-1]
            if tail in ("dict", "defaultdict", "OrderedDict", "list"):
                return True
        return False

    def _local_non_persistent_containers(fn: ast.AST) -> Set[str]:
        """Collect variable names assigned a freshly created local dict/list inside `fn` that are
        NOT `global`/`nonlocal`, NOT stored onto `self`/`cls` attributes, and NOT assigned from
        persistent state.
        """
        nonlocal_or_global: Set[str] = set()
        fresh_locals: Set[str] = set()
        non_fresh_assigned: Set[str] = set()
        escaped_to_persistent: Set[str] = set()

        for n in _walk_fn_body(fn):
            if isinstance(n, (ast.Global, ast.Nonlocal)):
                nonlocal_or_global.update(n.names)
            elif isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Name):
                        if _is_fresh_local_container_expr(n.value):
                            fresh_locals.add(t.id)
                        else:
                            non_fresh_assigned.add(t.id)
                    elif isinstance(t, ast.Attribute) and isinstance(n.value, ast.Name):
                        # e.g. `self._cache = d` -> `d` escapes to persistent instance state!
                        escaped_to_persistent.add(n.value.id)
                    elif isinstance(t, ast.Subscript) and isinstance(n.value, ast.Name):
                        # e.g. `GLOBAL_CACHE[k] = d` -> `d` may escape to persistent state
                        if isinstance(t.value, ast.Attribute) or (isinstance(t.value, ast.Name) and t.value.id not in fresh_locals):
                            escaped_to_persistent.add(n.value.id)
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value is not None:
                if _is_fresh_local_container_expr(n.value):
                    fresh_locals.add(n.target.id)
                else:
                    non_fresh_assigned.add(n.target.id)

        return fresh_locals - nonlocal_or_global - non_fresh_assigned - escaped_to_persistent

    def _is_persistent_cache_lookup(expr: ast.AST, local_new_containers: Set[str]) -> Optional[str]:
        """Only match cross-call persistent dict/subscript cache containers — NEVER function-local
        newly created dicts (`errors = {}`) and NEVER single-shot attributes cleared before calls!
        """
        container_node: Optional[ast.AST] = None
        kind = ""
        if isinstance(expr, ast.Subscript):
            container_node = expr.value
            kind = "subscript"
        elif isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "get":
            container_node = expr.func.value
            kind = "dict_get"
        elif isinstance(expr, ast.Attribute):
            if expr.attr in reset_to_none_attrs:
                return None
            # Plain single-shot instance attributes are NOT proven cross-call persistent caches
            return None
        else:
            return None

        # Inline dict/list literal (`{...}[k]`) is strictly local, never a cross-call cache
        if isinstance(container_node, (ast.Dict, ast.DictComp, ast.List, ast.ListComp)):
            return None
        # Walk root of container_node
        root = container_node
        while isinstance(root, (ast.Subscript, ast.Attribute)):
            if isinstance(root, ast.Attribute) and root.attr in reset_to_none_attrs:
                return None
            root = root.value
        if isinstance(root, ast.Name) and root.id in local_new_containers:
            return None
        base = _attr_chain(container_node)
        return f"{kind}:{base or 'dict'}"

    def _is_with_traceback_none(expr: ast.AST) -> bool:
        return (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "with_traceback"
            and len(expr.args) == 1
            and _is_const_none(expr.args[0])
        )

    for qual, (fn, rel, lines) in func_asts.items():
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        sym = qual.split("::", 1)[1]
        bucket = common.bucket_of(rel, changed)

        local_new_containers = _local_non_persistent_containers(fn)
        handler_vars: Set[str] = set()
        lookup_vars: Dict[str, str] = {}
        for n in _walk_fn_body(fn):
            if isinstance(n, ast.ExceptHandler) and n.name:
                handler_vars.add(n.name)
            elif isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                src = _is_persistent_cache_lookup(n.value, local_new_containers)
                if src is not None:
                    lookup_vars[n.targets[0].id] = src
                else:
                    lookup_vars.pop(n.targets[0].id, None)
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value is not None:
                src = _is_persistent_cache_lookup(n.value, local_new_containers)
                if src is not None:
                    lookup_vars[n.target.id] = src
                else:
                    lookup_vars.pop(n.target.id, None)

        for n in _walk_fn_body(fn):
            if not isinstance(n, ast.Raise) or n.exc is None:
                continue
            exc = n.exc
            if _is_with_traceback_none(exc):
                inner = exc.func.value  # type: ignore[attr-defined]
                if (isinstance(inner, ast.Name) and inner.id in lookup_vars) or _is_persistent_cache_lookup(inner, local_new_containers) is not None:
                    safe_with_tb_none.append({
                        "path": rel,
                        "line": n.lineno,
                        "symbol": sym,
                        "snippet": common.snippet_at(lines, n.lineno),
                    })
                continue

            direct_src = _is_persistent_cache_lookup(exc, local_new_containers)
            if direct_src is not None:
                hits.append({
                    "rule": "v5_cached_exc_naked_reraise",
                    "status": "retired_from_fast_gate",
                    "gate_eligible": False,
                    "motif": "H",
                    "tier": "informational",
                    "path": rel,
                    "line": n.lineno,
                    "symbol": sym,
                    "bucket": bucket,
                    "origin": direct_src,
                    "detail": f"[已退出快门禁] 持久缓存容器异常裸重抛: `{direct_src}` 未调 `.with_traceback(None)`",
                    "snippet": common.snippet_at(lines, n.lineno),
                })
                continue

            if isinstance(exc, ast.Name) and exc.id in lookup_vars and exc.id not in handler_vars:
                hits.append({
                    "rule": "v5_cached_exc_naked_reraise",
                    "status": "retired_from_fast_gate",
                    "gate_eligible": False,
                    "motif": "H",
                    "tier": "informational",
                    "path": rel,
                    "line": n.lineno,
                    "symbol": sym,
                    "bucket": bucket,
                    "var": exc.id,
                    "origin": lookup_vars[exc.id],
                    "detail": f"[已退出快门禁] 持久缓存容器异常裸重抛: `{exc.id}` 来自 `{lookup_vars[exc.id]}` 未调 `.with_traceback(None)`",
                    "snippet": common.snippet_at(lines, n.lineno),
                })

    stats = {
        "status": "retired_from_fast_gate",
        "gate_eligible": False,
        "violations": len(hits),
        "safe_with_traceback_none_count": len(safe_with_tb_none),
        "safe_with_traceback_none_sites": safe_with_tb_none,
        "single_shot_reset_attrs_excluded_count": len(reset_to_none_attrs),
    }
    return hits, stats


# ---------------------------------------------------------------------------
# 15. NEW V5 Rule C6: `v5_m152_cross_request_mutated_cache` (Motif M, Precision-Hardened)
# ---------------------------------------------------------------------------

def run_v5_m152_cross_request_mutated_cache(
    trees: Dict[str, Tuple[ast.Module, List[str]]],
    func_asts: Dict[str, Tuple[ast.AST, str, List[str]]],
    index: ReferenceIndex,
    changed: Set[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """NEW V5 Rule (`v5_m152_cross_request_mutated_cache`, Motif M):
    ONLY emit active finding when ALL THREE hold:
      1. True cross-request lifetime: module global mutable container, `@lru_cache`/`@cache`,
         class attribute mutable container, or `app.extensions[...]`
         (NEVER request-scoped `BatchFactScope` / per-request instance `self._cache` / `@cached_property`!)
      2. Escapes via public return (without fresh copy).
      3. Consumer ACTUALLY mutates the returned container.
    If (1)+(2) hold with 0 consumer mutations, record in `stats["cross_request_contract_risk"]` (NOT active alert!).
    """
    mod_mutable_globals: Dict[str, Set[str]] = defaultdict(set)
    class_mutable_attrs: Dict[Tuple[str, str], Set[str]] = defaultdict(set)

    def _is_mutable_ctor(expr: Optional[ast.expr]) -> bool:
        if expr is None:
            return False
        if isinstance(expr, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)):
            return True
        if isinstance(expr, ast.Call):
            tail = _attr_chain(expr.func).split(".")[-1]
            if tail in ("dict", "list", "set", "defaultdict", "OrderedDict", "Counter", "deque"):
                return True
        return False

    def _is_immutable_or_copy(expr: Optional[ast.expr]) -> bool:
        if expr is None:
            return True
        if isinstance(expr, (ast.Constant, ast.Tuple, ast.JoinedStr, ast.ListComp, ast.DictComp, ast.SetComp)):
            return True
        if isinstance(expr, ast.Call):
            tail = _attr_chain(expr.func).split(".")[-1]
            if tail in ("tuple", "frozenset", "int", "float", "str", "bool", "MappingProxyType", "copy", "deepcopy", "dict", "list", "set"):
                return True
        return False

    for rel, (tree, _lines) in trees.items():
        for st in tree.body:
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                if _is_mutable_ctor(st.value):
                    mod_mutable_globals[rel].add(st.targets[0].id)
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and _is_mutable_ctor(st.value):
                mod_mutable_globals[rel].add(st.target.id)
            elif isinstance(st, ast.ClassDef):
                cname = st.name
                for cst in st.body:
                    if isinstance(cst, ast.Assign) and len(cst.targets) == 1 and isinstance(cst.targets[0], ast.Name):
                        if _is_mutable_ctor(cst.value):
                            class_mutable_attrs[(rel, cname)].add(cst.targets[0].id)
                    elif isinstance(cst, ast.AnnAssign) and isinstance(cst.target, ast.Name) and _is_mutable_ctor(cst.value):
                        class_mutable_attrs[(rel, cname)].add(cst.target.id)

    def _returns_mutable_container(fn: ast.AST) -> bool:
        rets = [n for n in _walk_fn_body(fn) if isinstance(n, ast.Return) and n.value is not None]
        if not rets:
            return False
        mut_locals: Set[str] = set()
        for n in _walk_fn_body(fn):
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                if _is_mutable_ctor(n.value):
                    mut_locals.add(n.targets[0].id)
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and _is_mutable_ctor(n.value):
                mut_locals.add(n.target.id)
        for r in rets:
            v = r.value
            assert v is not None
            if _is_mutable_ctor(v) or (isinstance(v, ast.Name) and v.id in mut_locals):
                return True
        return False

    def _check_consumer_mutations(target_qual: str) -> List[str]:
        mut_sites: List[str] = []
        for ref in index.references.get(target_qual, ()):
            if ref.origin == TEST or ref.kind not in (CALL, PROPERTY):
                continue
            caller_info = func_asts.get(ref.source_qual)
            if caller_info is None:
                continue
            caller_fn, c_rel, _clines = caller_info
            for n in _walk_fn_body(caller_fn):
                if _node_span(n) != ref.span:
                    continue
                parent = getattr(n, "_parent", None)
                if isinstance(parent, ast.Attribute) and parent.attr in MUTATING_METHODS:
                    gp = getattr(parent, "_parent", None)
                    if isinstance(gp, ast.Call) and gp.func is parent:
                        mut_sites.append(f"{c_rel}:{gp.lineno} ({parent.attr})")
                        continue
                if isinstance(parent, ast.Subscript) and isinstance(parent.ctx, (ast.Store, ast.Del)):
                    mut_sites.append(f"{c_rel}:{parent.lineno} (subscript_mut)")
                    continue
                assigned_var: Optional[str] = None
                if isinstance(parent, ast.Assign) and len(parent.targets) == 1 and isinstance(parent.targets[0], ast.Name):
                    assigned_var = parent.targets[0].id
                elif isinstance(parent, ast.AnnAssign) and isinstance(parent.target, ast.Name):
                    assigned_var = parent.target.id
                if assigned_var:
                    rebound = False
                    for cn in _walk_fn_body(caller_fn):
                        if getattr(cn, "lineno", 0) <= n.lineno:
                            continue
                        # Stop tracking if consumer rebinds `assigned_var = ...` to a fresh object!
                        if isinstance(cn, ast.Assign) and any(isinstance(t, ast.Name) and t.id == assigned_var for t in cn.targets):
                            rebound = True
                            break
                        if isinstance(cn, ast.AnnAssign) and isinstance(cn.target, ast.Name) and cn.target.id == assigned_var:
                            rebound = True
                            break
                        if isinstance(cn, ast.Call) and isinstance(cn.func, ast.Attribute):
                            if isinstance(cn.func.value, ast.Name) and cn.func.value.id == assigned_var and cn.func.attr in MUTATING_METHODS:
                                mut_sites.append(f"{c_rel}:{cn.lineno} ({assigned_var}.{cn.func.attr})")
                                break
                        elif isinstance(cn, (ast.Assign, ast.AugAssign)):
                            tgts = cn.targets if isinstance(cn, ast.Assign) else [cn.target]
                            for t in tgts:
                                if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == assigned_var:
                                    mut_sites.append(f"{c_rel}:{cn.lineno} ({assigned_var}[...]=)")
                                    break
                        elif isinstance(cn, ast.Delete):
                            for t in cn.targets:
                                if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == assigned_var:
                                    mut_sites.append(f"{c_rel}:{cn.lineno} (del {assigned_var}[...])")
                                    break
                    if rebound:
                        continue
        return list(dict.fromkeys(mut_sites))

    active_hits: List[Dict[str, Any]] = []
    contract_risks: List[Dict[str, Any]] = []

    for qual, (fn, rel, lines) in func_asts.items():
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        sym = qual.split("::", 1)[1]
        if fn.name.startswith("_"):
            continue
        parent = getattr(fn, "_parent", None)
        cls_name = parent.name if isinstance(parent, ast.ClassDef) else ""
        if cls_name.startswith("_"):
            continue

        shared_source: Optional[str] = None
        escape_line = fn.lineno
        decos = [_attr_chain(d.func if isinstance(d, ast.Call) else d) for d in fn.decorator_list]
        is_lru = any(d.endswith("lru_cache") or d.endswith(".cache") or d == "cache" for d in decos)

        if is_lru and _returns_mutable_container(fn):
            shared_source = "@lru_cache"
            rets = [n for n in _walk_fn_body(fn) if isinstance(n, ast.Return) and n.value is not None]
            if rets:
                escape_line = rets[0].lineno
        else:
            g_muts = mod_mutable_globals.get(rel, set())
            c_muts = class_mutable_attrs.get((rel, cls_name), set())
            for n in _walk_fn_body(fn):
                if not (isinstance(n, ast.Return) and n.value is not None):
                    continue
                rv = n.value
                if _is_immutable_or_copy(rv):
                    continue
                if isinstance(rv, ast.Name) and rv.id in g_muts:
                    shared_source = f"module_global:{rv.id}"
                    escape_line = n.lineno
                    break
                if isinstance(rv, ast.Attribute) and isinstance(rv.value, ast.Name) and rv.value.id in ("cls", cls_name) and rv.attr in c_muts:
                    shared_source = f"class_attr:{cls_name}.{rv.attr}"
                    escape_line = n.lineno
                    break
                # NOTE: Do NOT blindly classify `app.extensions[...]` as a mutable container (often holds services/callables!).
                # Only consider `app.extensions` if the return annotation explicitly declares a mutable container.
                ret_ann = _attr_chain(fn.returns.value if isinstance(fn.returns, ast.Subscript) else fn.returns) if fn.returns is not None else ""
                ret_is_mut_container = ret_ann.split(".")[-1] in ("dict", "Dict", "list", "List", "set", "Set", "MutableMapping")
                if ret_is_mut_container and isinstance(rv, ast.Subscript) and _attr_chain(rv.value).endswith("app.extensions"):
                    shared_source = "app.extensions"
                    escape_line = n.lineno
                    break
                if ret_is_mut_container and isinstance(rv, ast.Call) and isinstance(rv.func, ast.Attribute) and rv.func.attr in ("get", "setdefault"):
                    if _attr_chain(rv.func.value).endswith("app.extensions"):
                        shared_source = "app.extensions"
                        escape_line = n.lineno
                        break

        if not shared_source:
            continue

        mut_sites = _check_consumer_mutations(qual)
        prod_callers = sum(
            1 for r in index.references.get(qual, ()) if r.origin != TEST and r.kind in (CALL, PROPERTY)
        )
        rec = {
            "rule": "v5_m152_cross_request_mutated_cache",
            "motif": "M",
            "path": rel,
            "line": escape_line,
            "symbol": sym,
            "bucket": common.bucket_of(rel, changed),
            "shared_source": shared_source,
            "prod_call_sites": prod_callers,
            "consumer_mutates": bool(mut_sites),
            "mutation_sites": mut_sites[:10],
            "tier": "high" if mut_sites else "informational",
            "detail": (
                f"跨请求共享缓存公开逃逸并被消费方原地改写: `{sym}` 返回 `{shared_source}`，"
                f"消费方突变点: {mut_sites[:3]}"
                if mut_sites
                else f"跨请求共享容器公开逃逸（0 消费方突变，仅契约提示）: `{sym}` 返回 `{shared_source}`"
            ),
            "snippet": common.snippet_at(lines, escape_line),
        }
        if mut_sites:
            active_hits.append(rec)
        else:
            contract_risks.append(rec)

    stats = {
        "status": "retired_from_fast_gate",
        "gate_eligible": False,
        "active_confirmed_mutated": len(active_hits),
        "cross_request_contract_risk_count": len(contract_risks),
        "cross_request_contract_risk": contract_risks,
    }
    return active_hits, stats


# ---------------------------------------------------------------------------
# 16. NEW V5 Rule C7: `v5_motif_l_diff_migration` (Motif L — Diff Guard Migration)
# ---------------------------------------------------------------------------

_DIFF_TRY_RE = re.compile(r"^\s*except\b")
_DIFF_GET_RE = re.compile(r"\.get\(\s*(['\"][A-Za-z0-9_.\-]+['\"])")
_DIFF_NONE_DEFAULT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=,)]+)?\s*=\s*None\b")
_DIFF_IS_NONE_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s+is\s+(?:not\s+)?None\b")
_HUNK_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")


def _extract_guard_tokens(line: str) -> List[Tuple[str, str]]:
    """Extract (guard_kind, token) pairs from a single diff line (without leading +/-)."""
    s = line.strip()
    if not s or s.startswith("#"):
        return []
    out: List[Tuple[str, str]] = []
    if _DIFF_TRY_RE.match(s):
        # Extract exception type name if present
        m = re.match(r"except\s+([A-Za-z0-9_.,\s()]+?)(?:\s+as\s+\w+)?\s*:", s)
        tok = re.sub(r"\s+", "", m.group(1)) if m else "bare"
        out.append(("try_except", tok))
    for m in _DIFF_GET_RE.finditer(s):
        out.append(("dict_get", m.group(1).strip("'\"")))
    if s.startswith(("def ", "async def ")):
        for m in _DIFF_NONE_DEFAULT_RE.finditer(s):
            out.append(("none_default", m.group(1)))
    else:
        for m in _DIFF_IS_NONE_RE.finditer(s):
            out.append(("none_guard", m.group(1)))
    return out


def run_v5_motif_l_diff_migration(
    func_asts: Dict[str, Tuple[ast.AST, str, List[str]]],
    fn_edges: Dict[str, List[CallEdgeSite]],
    changed: Set[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """NEW V5 Rule (`v5_motif_l_diff_migration`, Motif L):
    Read-only `git diff HEAD -- core/ data/ web/`:
    Whenever a function deleted a `try/except`, `.get(k, ...)`, or `=None` / `is None` guard,
    inspect whether a direct callee added a matching guard in the SAME diff!
    """
    try:
        diff_text = subprocess.check_output(
            ["git", "-C", REPO_ROOT, "--no-optional-locks", "diff", "-U0", "HEAD", "--", "core/", "data/", "web/"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        return [], {"error": str(exc)}

    # Build per-file function line-range index from current working-tree ASTs
    fn_ranges_by_rel: Dict[str, List[Tuple[int, int, str]]] = defaultdict(list)
    for qual, (fn, rel, _lines) in func_asts.items():
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = fn.lineno
            end = getattr(fn, "end_lineno", start) or start
            fn_ranges_by_rel[rel].append((start, end, qual))
    for rel in fn_ranges_by_rel:
        # Sort smallest span first so nested functions match more specifically
        fn_ranges_by_rel[rel].sort(key=lambda t: (t[1] - t[0], t[0]))

    def _enclosing_qual(rel: str, new_line: int) -> Optional[str]:
        for start, end, qual in fn_ranges_by_rel.get(rel, ()):
            if start <= new_line <= end:
                return qual
        return None

    # Parse unified diff with -U0: map deleted and added guard tokens to enclosing function in current file
    deleted_by_fn: Dict[str, List[Tuple[str, str, int, str]]] = defaultdict(list)  # qual -> [(kind, tok, anchor_new_line, raw)]
    added_by_fn: Dict[str, List[Tuple[str, str, int, str]]] = defaultdict(list)

    cur_rel: Optional[str] = None
    cur_new_line = 0
    files_in_diff: Set[str] = set()

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++ b/"):
            rel = raw_line[6:].strip()
            cur_rel = rel if rel.endswith(".py") else None
            if cur_rel:
                files_in_diff.add(cur_rel)
            continue
        if raw_line.startswith("--- "):
            continue
        if cur_rel is None:
            continue
        hm = _HUNK_RE.match(raw_line)
        if hm:
            cur_new_line = int(hm.group(3))
            continue
        if raw_line.startswith("-") and not raw_line.startswith("---"):
            code = raw_line[1:]
            guards = _extract_guard_tokens(code)
            if guards:
                anchor = max(1, cur_new_line)
                q = _enclosing_qual(cur_rel, anchor)
                if q is not None:
                    for gk, tok in guards:
                        deleted_by_fn[q].append((gk, tok, anchor, code.strip()[:100]))
        elif raw_line.startswith("+") and not raw_line.startswith("+++"):
            code = raw_line[1:]
            guards = _extract_guard_tokens(code)
            if guards:
                q = _enclosing_qual(cur_rel, cur_new_line)
                if q is not None:
                    for gk, tok in guards:
                        added_by_fn[q].append((gk, tok, cur_new_line, code.strip()[:100]))
            cur_new_line += 1

    # Remove net-zero edits within the SAME function (refactoring/reformatting same guard inside same function)
    net_deleted_by_fn: Dict[str, List[Tuple[str, str, int, str]]] = {}
    for q, dels in deleted_by_fn.items():
        add_counts = Counter((gk, tok) for gk, tok, _, _ in added_by_fn.get(q, ()))
        rem: List[Tuple[str, str, int, str]] = []
        for item in dels:
            key = (item[0], item[1])
            if add_counts[key] > 0:
                add_counts[key] -= 1
            else:
                rem.append(item)
        if rem:
            net_deleted_by_fn[q] = rem

    net_added_by_fn: Dict[str, List[Tuple[str, str, int, str]]] = {}
    for q, adds in added_by_fn.items():
        del_counts = Counter((gk, tok) for gk, tok, _, _ in deleted_by_fn.get(q, ()))
        rem = []
        for item in adds:
            key = (item[0], item[1])
            if del_counts[key] > 0:
                del_counts[key] -= 1
            else:
                rem.append(item)
        if rem:
            net_added_by_fn[q] = rem

    # Match: caller `F` net-deleted guard `(gk, tok)` AND direct callee `C` net-added matching guard in SAME diff!
    hits: List[Dict[str, Any]] = []
    seen_pairs: Set[Tuple[str, str, str, str]] = set()
    del_kind_counts: Counter = Counter()
    for dels in net_deleted_by_fn.values():
        for gk, _, _, _ in dels:
            del_kind_counts[gk] += 1

    def _guard_family(gk: str) -> str:
        return "none_guard" if gk in ("none_default", "none_guard") else gk

    for caller_q, dels in sorted(net_deleted_by_fn.items()):
        callee_quals = sorted({e.dst_qual for e in fn_edges.get(caller_q, ()) if e.certainty == "definite"})
        if not callee_quals:
            continue
        _cfn, c_rel, c_lines = func_asts[caller_q]
        c_sym = caller_q.split("::", 1)[1]
        bucket = common.bucket_of(c_rel, changed)

        for gk, tok, d_line, d_code in dels:
            fam = _guard_family(gk)
            for callee_q in callee_quals:
                c_adds = net_added_by_fn.get(callee_q)
                if not c_adds:
                    continue
                for agk, atok, a_line, a_code in c_adds:
                    if _guard_family(agk) != fam:
                        continue
                    # Require exact token match for dict_get / none_guard / none_default to guarantee high SNR!
                    # For try_except, match exact exception OR broad/overlapping exception.
                    exact_match = (tok == atok)
                    if fam == "dict_get" and not exact_match:
                        continue
                    if fam == "none_guard" and (not exact_match or len(tok) < 2):
                        continue
                    if fam == "try_except" and not (exact_match or tok in atok or atok in tok or "Exception" in (tok, atok)):
                        continue
                    pkey = (caller_q, callee_q, fam, tok)
                    if pkey in seen_pairs:
                        continue
                    seen_pairs.add(pkey)
                    callee_rel = callee_q.split("::", 1)[0]
                    callee_sym = callee_q.split("::", 1)[1]
                    hits.append({
                        "rule": "v5_motif_l_diff_migration",
                        "motif": "L",
                        "tier": "high" if exact_match else "medium",
                        "path": c_rel,
                        "line": d_line,
                        "symbol": c_sym,
                        "callee_path": callee_rel,
                        "callee_line": a_line,
                        "callee_symbol": callee_sym,
                        "bucket": bucket,
                        "guard_kind": fam,
                        "guard_token": tok,
                        "exact_token_match": exact_match,
                        "deleted_code": d_code,
                        "added_code_in_callee": a_code,
                        "detail": (
                            f"疑似搬家式兜底迁移 [{fam}:{tok}]: 调用方 `{c_sym}` (L{d_line}) 在 diff 中删除守卫，"
                            f"同时直接被调 `{callee_sym}` ({callee_rel}:L{a_line}) 在同一 diff 中新增匹配守卫"
                        ),
                        "snippet": f"DEL {c_rel}:L{d_line}: {d_code[:65]} || ADD {callee_rel}:L{a_line}: {a_code[:65]}",
                    })

    stats = {
        "py_files_in_diff": len(files_in_diff),
        "functions_with_net_deleted_guards": len(net_deleted_by_fn),
        "functions_with_net_added_guards": len(net_added_by_fn),
        "net_deleted_guards_by_kind": dict(del_kind_counts),
        "suspected_migrations_count": len(hits),
    }
    return hits, stats


# ---------------------------------------------------------------------------
# 17. Main Driver
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EffectFacts:
    """Program-wide AST / SQL / call-edge facts shared by Ordered Effects, MayThrow, Select/DML N+1 and the
    newer V5 rules; built once per `AnalysisContext` (full repo in `main`, isolated bundles in M5 controls)."""

    trees: Dict[str, Tuple[ast.Module, List[str]]]
    func_asts: Dict[str, Tuple[ast.AST, str, List[str]]]
    direct_sqls: Dict[str, List[DirectSqlOp]]
    fn_edges: Dict[str, List[CallEdgeSite]]
    unresolved_sites: Set[Tuple[str, int, int, str]]
    mod_small_consts: Dict[str, Dict[str, int]]
    enum_classes_by_rel: Dict[str, Set[str]]
    all_enum_names: Set[str]


def build_effect_facts(ctx: AnalysisContext) -> EffectFacts:
    t_m3 = time.time()
    tables_meta = ctx.sql_schema.get("tables", {})
    known_tables = set(tables_meta.keys())
    singleton_tables = {
        t for t, m in tables_meta.items()
        if m.get("is_singleton") or m.get("tier") == "singleton"
    }

    trees: Dict[str, Tuple[ast.Module, List[str]]] = {}
    for rel, mod in ctx.program.modules.items():
        if role_of(rel) == PRODUCTION:
            trees[rel] = (mod.tree, ctx.lines_by_rel.get(rel, []))

    by_rel_line: Dict[Tuple[str, int], str] = {
        (fdef.rel, fdef.line): qual for qual, fdef in ctx.index.functions.items()
    }
    func_asts: Dict[str, Tuple[ast.AST, str, List[str]]] = {}
    method_name_to_quals: Dict[str, List[str]] = defaultdict(list)

    for rel, (tree, lines) in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = by_rel_line.get((rel, node.lineno))
                if qual is None:
                    parent = getattr(node, "_parent", None)
                    if isinstance(parent, ast.ClassDef):
                        qual = f"{rel}::{parent.name}.{node.name}"
                    elif isinstance(parent, ast.Module):
                        qual = f"{rel}::{node.name}"
                    else:
                        continue
                func_asts[qual] = (node, rel, lines)
                if isinstance(getattr(node, "_parent", None), ast.ClassDef):
                    method_name_to_quals[node.name].append(qual)

    callsite_refs: Dict[Tuple[str, Tuple[int, int, int, int]], List[Tuple[str, Reference]]] = defaultdict(list)
    callsite_line_refs: Dict[Tuple[str, int, int], List[Tuple[str, Reference]]] = defaultdict(list)
    for target, refs in ctx.index.references.items():
        for r in refs:
            if r.origin == TEST or r.kind not in (CALL, CONSTRUCTOR, PROPERTY):
                continue
            callsite_refs[(r.source_qual, r.span)].append((target, r))
            callsite_line_refs[(r.source_qual, r.line, r.col)].append((target, r))

    unresolved_sites: Set[Tuple[str, int, int, str]] = set()
    for name, sites in ctx.index.unresolved_attributes.items():
        for s in sites:
            if s.origin != TEST:
                unresolved_sites.add((s.source_rel, s.line, s.col, name))

    mod_str_consts, mod_small_consts, enum_classes_by_rel, all_enum_names = _collect_module_consts_and_enums(trees)

    direct_sqls: Dict[str, List[DirectSqlOp]] = {}
    fn_edges: Dict[str, List[CallEdgeSite]] = {}
    for qual, (fn, rel, _lines) in func_asts.items():
        dsqls, edges = _collect_fn_facts(
            qual, fn, rel, mod_str_consts.get(rel, {}), known_tables, singleton_tables,
            callsite_refs, callsite_line_refs, unresolved_sites, method_name_to_quals,
            func_asts, ctx.index.functions,
        )
        direct_sqls[qual] = dsqls
        fn_edges[qual] = edges

    print(
        f"[v5_static] facts ready in {time.time() - t_m3:.2f}s: "
        f"direct_sql_ops={sum(len(v) for v in direct_sqls.values())} "
        f"(reads={sum(1 for v in direct_sqls.values() for o in v if o.op == 'READ')}, "
        f"writes={sum(1 for v in direct_sqls.values() for o in v if o.op == 'WRITE')}), "
        f"call_edges={sum(len(v) for v in fn_edges.values())}"
    )
    return EffectFacts(
        trees=trees,
        func_asts=func_asts,
        direct_sqls=direct_sqls,
        fn_edges=fn_edges,
        unresolved_sites=unresolved_sites,
        mod_small_consts=mod_small_consts,
        enum_classes_by_rel=enum_classes_by_rel,
        all_enum_names=all_enum_names,
    )



def main() -> None:
    t0 = time.time()
    ctx = build_context()
    stale_readers = sorted(q for q in TABLE_ROW_READERS if q not in ctx.program.by_qual)
    if stale_readers:
        raise RuntimeError(f"TABLE_ROW_READERS binds symbols missing from the work tree: {stale_readers}")

    # 1. Fixed V4 M2 (Must-Dataflow) + `v5_never_omitted_default`
    engine = MustDataflowEngine(ctx)
    engine.solve()

    m2_hits: List[Dict[str, Any]] = []
    m2_hits.extend(engine.hits)  # v5_must_key_redundant_get + v5_notnull_col_redundant_guard
    never_none_hits = extract_never_none_params(engine)
    m2_hits.extend(never_none_hits)
    never_none_keys = {(f"{h['path']}::{h['symbol']}", h["param"]) for h in never_none_hits}
    never_omitted_hits, never_omitted_stats = extract_never_omitted_defaults(engine, never_none_keys)
    mock_hits = extract_static_mock_life_support(engine)
    copy_hits = extract_unmutated_copies(engine)
    m2_hits.extend(mock_hits)
    m2_hits.extend(copy_hits)

    # 2. Build shared AST / SQL / CallEdge facts for Ordered Effects, MayThrow & New V5 Rules
    facts = build_effect_facts(ctx)
    trees = facts.trees
    func_asts = facts.func_asts
    fn_edges = facts.fn_edges
    direct_sqls = facts.direct_sqls
    unresolved_sites = facts.unresolved_sites

    # 3. Fixed V4 Core Effects & MayThrow Rules
    maythrow_hits, maythrow_stats = run_strict_maythrow_analysis(func_asts, fn_edges, unresolved_sites, ctx.changed)
    reread_hits, reread_stats = run_tx_write_then_reread_analysis(func_asts, direct_sqls, fn_edges, ctx.changed)
    select_n1_hits, dml_n1_hits, n1_stats = run_loop_n_plus_1_analysis(facts, ctx.changed)

    # 4. Seven NEW High-SNR V5 Static Rules
    float_drift_hits, float_drift_stats = run_v5_float_drift_threshold(func_asts, ctx.changed)
    eager_default_hits, eager_default_stats = run_v5_eager_default_call(func_asts, ctx.changed)
    lru_method_hits, lru_method_stats = run_v5_lru_cache_on_method(trees, ctx.changed)
    cached_exc_hits, cached_exc_stats = run_v5_cached_exc_naked_reraise(func_asts, ctx.changed)
    m152_hits, m152_stats = run_v5_m152_cross_request_mutated_cache(trees, func_asts, ctx.index, ctx.changed)
    motif_l_hits, motif_l_stats = run_v5_motif_l_diff_migration(func_asts, fn_edges, ctx.changed)

    all_hits: List[Dict[str, Any]] = [
        *m2_hits,
        *never_omitted_hits,
        *maythrow_hits,
        *reread_hits,
        *select_n1_hits,
        *dml_n1_hits,
        *float_drift_hits,
        *eager_default_hits,
        *lru_method_hits,
        *cached_exc_hits,
        *m152_hits,
        *motif_l_hits,
    ]
    all_hits.sort(key=lambda h: (h["rule"], h["path"], h["line"], h.get("col", 0), h.get("symbol", "")))

    # Build by_rule summary with A/B and tier breakdowns
    all_rule_names = [
        "v5_must_key_redundant_get",
        "v5_notnull_col_redundant_guard",
        "v5_never_none_param",
        "v5_static_mock_life_support",
        "v5_unmutated_copy_in_scope",
        "v5_maythrow_overbroad_except",
        "v5_tx_write_then_reread",
        "v5_loop_select_n_plus_1",
        "v5_loop_dml_n_plus_1",
        "v5_float_drift_threshold",
        "v5_eager_default_call",
        "v5_lru_cache_on_method",
        "v5_cached_exc_naked_reraise",
        "v5_never_omitted_default",
        "v5_m152_cross_request_mutated_cache",
        "v5_motif_l_diff_migration",
    ]
    by_rule: Dict[str, Dict[str, int]] = {
        r: {"total": 0, "A": 0, "B": 0, "high": 0, "medium": 0} for r in all_rule_names
    }
    for h in all_hits:
        r = h["rule"]
        if r not in by_rule:
            by_rule[r] = {"total": 0, "A": 0, "B": 0, "high": 0, "medium": 0}
        by_rule[r]["total"] += 1
        by_rule[r][h["bucket"]] += 1
        tier = h.get("tier", "medium")
        if tier in ("high", "medium"):
            by_rule[r][tier] += 1

    # Verify side_batch_labels return fact wasn't mis-seeded as RowListShape
    sbl_qual = "data/repositories/workbench_run_repo.py::WorkbenchRunRepository.side_batch_labels"
    sbl_ret = engine.facts.get(("return", sbl_qual, ""), BOTTOM)
    sbl_check = {
        "in_repo_method_shapes": sbl_qual in ctx.repo_method_shapes,
        "in_authoritative_sql_returns": sbl_qual in engine.authoritative_sql_returns,
        "has_row_list_shape": sbl_ret.row_list_shape is not None,
        "has_dict_shape": sbl_ret.dict_shape is not None,
        "return_fact_kind": sbl_ret.kind,
        "return_fact_null": sbl_ret.null.value,
    }

    output = {
        "schema_version": "v5_module2_static_precision",
        "total_hits": len(all_hits),
        "retired_v4_noise_rules": [
            "v4_e3_mode_discard_heavy",
            "v4_i1_temp_attr_smuggling",
            "v4_j1_constant_set_divergence",
            "v4_m152_shared_cache_escape (request-scoped)",
            "v4_none_relay_chain (middle-default bloat)",
        ],
        "by_rule": by_rule,
        "stats": {
            "elapsed_seconds": round(time.time() - t0, 2),
            "must_dataflow": {
                "prod_units": len(engine.units),
                "closed_init_count": engine.closed_init_count,
                "complete_params": sum(1 for v in engine.param_complete.values() if v),
                "authoritative_sql_returns": len(engine.authoritative_sql_returns),
                "sql_site_shapes_loaded": len(ctx.sql_site_shapes),
                "open_reason_counts": dict(Counter(r.split(":", 1)[0] for r in engine.func_open_reason.values())),
                "side_batch_labels_verification": sbl_check,
                "notnull_or_informational_count": len(getattr(engine, "notnull_or_informational", [])),
                "notnull_or_informational": getattr(engine, "notnull_or_informational", []),
            },
            "maythrow": maythrow_stats,
            "tx_reread": reread_stats,
            "loop_n_plus_1": n1_stats,
            "float_drift": float_drift_stats,
            "eager_default": eager_default_stats,
            "lru_cache_on_method": lru_method_stats,
            "cached_exc_naked_reraise": cached_exc_stats,
            "never_omitted_default": never_omitted_stats,
            "m152_cross_request": m152_stats,
            "motif_l_diff_migration": motif_l_stats,
        },
        "hits": all_hits,
    }

    out_path = common.save_json("v5_static_precision.json", output)
    print(f"\n[v5_static] DONE in {time.time() - t0:.1f}s -> {out_path}")
    print(f"[v5_static] total_hits = {len(all_hits)}")
    for r in all_rule_names:
        st = by_rule[r]
        print(f"  {r:38s} total={st['total']:4d}  A={st['A']:4d}  B={st['B']:4d}  high={st['high']:4d}  med={st['medium']:4d}")


if __name__ == "__main__":
    main()
