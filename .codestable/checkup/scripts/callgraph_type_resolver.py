"""调用图两档消歧器：轻量 AST 类型推断（Tier 1） + 重型 SCIP / Runtime 融合（Tier 2）。

- Tier 1（默认开启，0 外部依赖，毫秒级）：
  利用 C3 MRO 类成员表（方法/属性/property 按类体执行顺序登记与遮蔽）、函数参数/返回值类型注解、
  类属性注解与 __init__ 赋值、跨函数调用点实参类型传播（2 轮不动点）、流敏感局部类型环境、
  super() 与 @property 访问，将属性方法调用与 property 读取消解为确定边。
- Tier 2（--mode deep 开启）：
  融合 SCIP 全量类型索引（index.scip）与 sys.setprofile 运行时调用边（runtime_edges.json），
  将命中的模糊边升级为确信边并补齐纯动态派发边。
"""

from __future__ import annotations

import ast
import itertools
import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, cast

import callgraph_call_sites as _callsites

from tools.dead_code_usage.source_ast import (
    ParsedSource,
    is_always_true_test,
    runtime_if_branches,
    type_checking_if_arm,
)

Edge = Dict[str, Any]
TypeEnv = Dict[str, FrozenSet[str]]
AttrCallSite = Tuple[ast.Call, _callsites.LexicalScope]
_TypeExitRecord = Tuple[TypeEnv, FrozenSet[str]]
_MAX_LOOP_ITERS = 16
_MAX_MRO_BRANCHES = 32

BUILTIN_TYPE_TAG = "__builtin__"
_DEFAULTDICT_PREFIX = "__defaultdict__:"


def _make_defaultdict_tag(elem_cls: str) -> str:
    return f"{_DEFAULTDICT_PREFIX}{elem_cls}"


def _defaultdict_elem_class(tag: str) -> Optional[str]:
    if tag.startswith(_DEFAULTDICT_PREFIX):
        return tag[len(_DEFAULTDICT_PREFIX) :]
    return None


def _is_builtin_like(tag: str) -> bool:
    return tag == BUILTIN_TYPE_TAG or tag.startswith(_DEFAULTDICT_PREFIX)


_FIRST_PARTY_TOP_MODS = frozenset({"src", "core", "web", "data", "app", "tools", "scripts", "desktop"})
BUILTIN_CONSTRUCTORS = frozenset(
    {
        "list",
        "dict",
        "set",
        "frozenset",
        "tuple",
        "str",
        "bytes",
        "bytearray",
        "int",
        "float",
        "bool",
        "defaultdict",
        "Counter",
        "deque",
        "OrderedDict",
        "Path",
        "PurePath",
        "PosixPath",
        "WindowsPath",
        "datetime",
        "date",
        "time",
        "timedelta",
        "re.compile",
        "io.StringIO",
        "io.BytesIO",
        "StringIO",
        "BytesIO",
        "sqlite3.connect",
        "logging.getLogger",
        "getLogger",
    }
)
BUILTIN_ANNOTATIONS = frozenset(
    {
        "list",
        "List",
        "Sequence",
        "MutableSequence",
        "Iterable",
        "Iterator",
        "Collection",
        "dict",
        "Dict",
        "Mapping",
        "MutableMapping",
        "Counter",
        "defaultdict",
        "OrderedDict",
        "set",
        "Set",
        "AbstractSet",
        "MutableSet",
        "frozenset",
        "FrozenSet",
        "tuple",
        "Tuple",
        "str",
        "bytes",
        "bytearray",
        "int",
        "float",
        "bool",
        "Path",
        "PurePath",
        "datetime",
        "date",
        "time",
        "timedelta",
        "Pattern",
        "Callable",
        "Connection",
        "Cursor",
        "Logger",
        "TextIO",
        "BinaryIO",
        "IO",
    }
)
CONTAINER_METHODS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "pop",
        "remove",
        "clear",
        "copy",
        "sort",
        "reverse",
        "index",
        "count",
        "get",
        "keys",
        "values",
        "items",
        "setdefault",
        "update",
        "popitem",
        "add",
        "discard",
        "union",
        "intersection",
        "difference",
        "strip",
        "lstrip",
        "rstrip",
        "split",
        "rsplit",
        "splitlines",
        "join",
        "replace",
        "lower",
        "upper",
        "startswith",
        "endswith",
        "find",
        "rfind",
        "encode",
        "decode",
        "format",
        "isascii",
        "isdigit",
        "isdecimal",
        "isalnum",
        "isalpha",
        "exists",
        "is_file",
        "is_dir",
        "read_text",
        "write_text",
        "read_bytes",
        "write_bytes",
        "mkdir",
        "unlink",
        "resolve",
        "glob",
        "rglob",
        "with_name",
        "with_suffix",
        "isoformat",
        "fromisoformat",
        "total_seconds",
        "strftime",
        "strptime",
        "close",
        "fetchone",
        "fetchall",
        "fetchmany",
        "commit",
        "rollback",
        "cursor",
        "execute",
        "executemany",
        "backup",
        "iter_rows",
        "set",
        "partition",
        "rpartition",
        "info",
        "debug",
        "warning",
        "error",
        "exception",
        "group",
        "groups",
    }
)
_CONTAINER_CHAIN_METHODS = frozenset({"setdefault", "get", "values", "keys", "items", "splitlines", "split", "strip"})
_WRAPPER_TYPES = ("Optional", "Union", "Annotated", "Final", "ClassVar")
_COMPREHENSION_NODES = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


@dataclass(frozen=True)
class ClassMember:
    """类命名空间内单个定型成员（按类体执行顺序登记）。"""

    kind: str  # "method" | "bound_classmethod" | "property" | "attr"
    qual: Optional[str] = None
    attr_types: FrozenSet[str] = frozenset()
    bound_cls: Optional[str] = None


@dataclass(frozen=True)
class _DataclassField:
    """``@dataclass`` 字段元数据（统一普通默认表达式与 ``default_factory``，按构造调用精确按需注入）。"""

    rel: str
    name: str
    init: bool
    is_init_var: bool
    ann_type: Optional[str]
    default_expr: Optional[ast.expr]
    factory_expr: Optional[ast.expr]
    factory_type: Optional[str]
    cscope: _callsites.LexicalScope


@dataclass
class _TypeExcAcc:
    """当前 ``try`` 层级的逐语句增量类型异常累加器。"""

    fscope: _callsites.LexicalScope
    env: TypeEnv
    escaped: FrozenSet[str] = frozenset()

    def merge(self, env: TypeEnv, escaped: FrozenSet[str]) -> None:
        self.env = _merge_type_envs(self.env, env)
        self.escaped = self.escaped | escaped


@dataclass
class _TypeMayRaiseAcc:
    """当前 ``with`` 层级的真实可抛点类型快照累加器（仅在可能抛异常的操作处合并）。"""

    fscope: _callsites.LexicalScope
    env: Optional[TypeEnv] = None
    escaped: FrozenSet[str] = frozenset()

    def merge(self, env: TypeEnv, escaped: FrozenSet[str]) -> None:
        if self.env is None:
            self.env = dict(env)
            self.escaped = escaped
            return
        self.env = _merge_type_envs(self.env, env)
        self.escaped = self.escaped | escaped


@dataclass
class _PropagationAcc:
    """单轮跨函数传播收集器（实参类型、接收者集合与 ``@dataclass`` 构造实参/缺省字段）。"""

    params: Dict[str, Dict[str, Set[str]]] = field(default_factory=lambda: defaultdict(lambda: defaultdict(set)))
    receivers: Dict[str, Set[str]] = field(default_factory=lambda: defaultdict(set))
    constructed_dataclasses: Set[str] = field(default_factory=set)
    omitted_dc_defaults: Dict[str, Set[str]] = field(default_factory=lambda: defaultdict(set))
    dc_field_types: Dict[str, Dict[str, Set[str]]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(set))
    )
    dc_unknown_fields: Dict[str, Set[str]] = field(default_factory=lambda: defaultdict(set))


@dataclass
class _TypeMemo:
    """单轮函数类型分析缓存与嵌套函数调用点/逃逸点自由变量类型投递表。"""

    func_types: Dict[str, Dict[int, FrozenSet[str]]] = field(default_factory=dict)
    nested_call_env: Dict[str, TypeEnv] = field(default_factory=lambda: defaultdict(dict))
    nested_escape_env: Dict[str, TypeEnv] = field(default_factory=lambda: defaultdict(dict))
    nested_escaped: Set[str] = field(default_factory=set)
    for_propagation: bool = False


@dataclass
class _TypeFlowResult:
    """流敏感类型转移结果（区分正常落出、break、continue、return、raise）。"""

    env: TypeEnv
    falls: bool
    escaped: FrozenSet[str]
    breaks: List[_TypeExitRecord]
    continues: List[_TypeExitRecord]
    returns: List[_TypeExitRecord]
    raises: List[_TypeExitRecord]


def _unwrap_annotation(node: Optional[ast.AST]) -> str:
    """从类型注解 AST 中提取核心类名或泛型容器名（剥离 Optional / Union / Annotated / 引号）。"""
    if node is None:
        return ""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        text = node.value.strip()
        if "[" in text:
            head, _, inner = text.partition("[")
            short_head = head.split(".")[-1].strip()
            if short_head in _WRAPPER_TYPES:
                first = inner.rstrip("]").split(",")[0].strip()
                return _unwrap_annotation(ast.Constant(value=first))
            return short_head
        if "|" in text:
            parts = [p.strip() for p in text.split("|") if p.strip() and p.strip() != "None"]
            return _unwrap_annotation(ast.Constant(value=parts[0])) if parts else ""
        return text
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _unwrap_annotation(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Subscript):
        wrapper = _unwrap_annotation(node.value)
        short_wrapper = wrapper.split(".")[-1]
        if short_wrapper in _WRAPPER_TYPES:
            slc = node.slice
            if isinstance(slc, ast.Index):
                slc = cast(Any, slc).value
            if isinstance(slc, ast.Tuple) and slc.elts:
                for elt in slc.elts:
                    name = _unwrap_annotation(elt)
                    if name and name != "None":
                        return name
            return _unwrap_annotation(slc)
        return short_wrapper or wrapper
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left = _unwrap_annotation(node.left)
        return left if left and left != "None" else _unwrap_annotation(node.right)
    return ""


def _annotation_outer_name(node: Optional[ast.AST]) -> str:
    """返回类型注解最外层修饰名（用于识别 ``ClassVar`` 与 ``InitVar``）。"""
    if node is None:
        return ""
    if isinstance(node, ast.Subscript):
        return _annotation_outer_name(node.value)
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        head = node.value.strip().partition("[")[0].strip()
        return head.split(".")[-1]
    return ""


def _dataclass_decorator_info(class_node: ast.ClassDef) -> Tuple[bool, bool]:
    """返回 ``(is_dataclass, generates_init)``，区分 ``@dataclass`` 与 ``@dataclass(init=False)``。"""
    for dec in class_node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if _callsites.receiver_text(target).split(".")[-1] == "dataclass":
            generates_init = True
            if isinstance(dec, ast.Call):
                for kw in dec.keywords:
                    if kw.arg == "init" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                        generates_init = False
            return True, generates_init
    return False, False


def _is_dataclass_field_call(expr: Optional[ast.AST]) -> bool:
    if not isinstance(expr, ast.Call):
        return False
    return _callsites.receiver_text(expr.func).split(".")[-1] == "field"


def _parse_dataclass_field_call(expr: Optional[ast.expr]) -> Tuple[bool, Optional[ast.expr], Optional[ast.expr]]:
    """解析 ``@dataclass`` 字段右值，返回 ``(init_flag, default_expr, default_factory_expr)``。"""
    if expr is None:
        return True, None, None
    if not _is_dataclass_field_call(expr):
        return True, expr, None
    assert isinstance(expr, ast.Call)
    init_flag = True
    default_expr: Optional[ast.expr] = None
    factory_expr: Optional[ast.expr] = None
    for kw in expr.keywords:
        if kw.arg == "init" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
            init_flag = False
        elif kw.arg == "default":
            default_expr = kw.value
        elif kw.arg == "default_factory":
            factory_expr = kw.value
    return init_flag, default_expr, factory_expr


def _extract_dataclass_default_factory(expr: Optional[ast.expr]) -> str:
    """提取 ``field(default_factory=...)`` 中的工厂类名或构造器名。"""
    _init_flag, _default_expr, factory_expr = _parse_dataclass_field_call(expr)
    return _callsites.receiver_text(factory_expr) if factory_expr is not None else ""


def _is_property_node(fnode: ast.AST) -> bool:
    if not isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    for dec in fnode.decorator_list:
        dname = _callsites.receiver_text(dec).split(".")[-1]
        if dname in ("property", "cached_property"):
            return True
    return False


def _is_property_accessor_node(fnode: ast.AST) -> bool:
    if not isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    for dec in fnode.decorator_list:
        if (
            isinstance(dec, ast.Attribute)
            and dec.attr in ("setter", "deleter")
            and isinstance(dec.value, ast.Name)
            and dec.value.id == fnode.name
        ):
            return True
    return False


def _is_staticmethod(fnode: ast.AST) -> bool:
    if not isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    return any(_callsites.receiver_text(dec).split(".")[-1] == "staticmethod" for dec in fnode.decorator_list)


def _is_classmethod(fnode: ast.AST) -> bool:
    if not isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    return any(_callsites.receiver_text(dec).split(".")[-1] == "classmethod" for dec in fnode.decorator_list)


def _strip_base_expr(base: ast.expr) -> ast.expr:
    cur = base
    while isinstance(cur, ast.Subscript):
        cur = cur.value
    return cur


def _is_external_atom(atom: _callsites.BindingAtom, known_modules: AbstractSet[str] = frozenset()) -> bool:
    if atom.kind not in ("import_module", "import_attr"):
        return False
    if atom.target in known_modules:
        return False
    root = atom.target.split(".")[0] if atom.target else ""
    return root not in _FIRST_PARTY_TOP_MODS


def _merge_type_envs(left: TypeEnv, right: TypeEnv) -> TypeEnv:
    merged: TypeEnv = {}
    for key in set(left) | set(right):
        lv = left.get(key, frozenset())
        rv = right.get(key, frozenset())
        merged[key] = lv | rv
    return merged


def _merge_type_exits(records: Sequence[_TypeExitRecord]) -> _TypeExitRecord:
    env = dict(records[0][0])
    escaped = records[0][1]
    for extra_env, extra_escaped in records[1:]:
        env = _merge_type_envs(env, extra_env)
        escaped = escaped | extra_escaped
    return env, escaped


def _c3_merge(
    ckey: str,
    base_mros: Sequence[Tuple[str, ...]],
    bases: Sequence[str],
) -> Optional[Tuple[str, ...]]:
    """对单分支基类序列执行标准 C3 线性化；冲突时返回 None（严禁 BFS 伪回退）。"""
    seqs: List[List[str]] = [list(mro) for mro in base_mros if mro]
    seqs.append(list(bases))
    order: List[str] = [ckey]
    while seqs:
        candidate: Optional[str] = None
        for seq in seqs:
            head = seq[0]
            if not any(head in other[1:] for other in seqs):
                candidate = head
                break
        if candidate is None:
            return None
        order.append(candidate)
        for seq in seqs:
            if seq[0] == candidate:
                seq.pop(0)
        seqs = [s for s in seqs if s]
    return tuple(order)


def _extract_target_names(target: ast.AST) -> List[str]:
    names: List[str] = []
    if isinstance(target, ast.Name):
        names.append(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.extend(_extract_target_names(elt))
    elif isinstance(target, ast.Starred):
        names.extend(_extract_target_names(target.value))
    return names


def _collect_import_atoms(
    stmts: Sequence[ast.stmt],
    rel: str,
    target: Dict[str, _callsites.BindingAtom],
    indexed_rels: AbstractSet[str],
    root_heads: AbstractSet[str],
) -> None:
    for node in stmts:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name.split(".")[0]
                mod = _callsites.resolve_import_alias_module(rel, alias.name, alias.asname, indexed_rels, root_heads)
                target[bound] = _callsites.BindingAtom("import_module", mod)
        elif isinstance(node, ast.ImportFrom):
            mod = _callsites.resolve_import_from_module(
                rel, int(node.level or 0), node.module, indexed_rels, root_heads
            )
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                target[bound] = _callsites.BindingAtom("import_attr", mod, alias.name)


def _collect_tc_imports_from_stmts(
    stmts: Sequence[ast.stmt],
    rel: str,
    tc_ifs: Mapping[int, bool],
    target: Dict[str, _callsites.BindingAtom],
    indexed_rels: AbstractSet[str],
    root_heads: AbstractSet[str],
) -> None:
    for node in stmts:
        if isinstance(node, ast.If):
            tc_arm = type_checking_if_arm(node, tc_ifs)
            if tc_arm is not None:
                _collect_import_atoms(tc_arm, rel, target, indexed_rels, root_heads)
            for arm in runtime_if_branches(node, tc_ifs):
                _collect_tc_imports_from_stmts(arm, rel, tc_ifs, target, indexed_rels, root_heads)


def _merge_type_env_into(dst: TypeEnv, src: Mapping[str, FrozenSet[str]]) -> None:
    for name, types in src.items():
        if not types:
            continue
        prev = dst.get(name)
        dst[name] = types if prev is None else (prev | types)


def filter_attr_candidates(
    caller_rel: str,
    method_name: str,
    candidates: List[str],
    all_funcs: Dict[str, Dict[str, Any]],
    local_imports: Dict[str, str],
) -> List[str]:
    """过滤未消解属性调用的候选目标，剔除内置容器重名方法与跨文件私有类假边。"""
    if method_name in CONTAINER_METHODS:
        return []
    imported_modules = set(local_imports.values())
    filtered: List[str] = []
    for cand in candidates:
        cinfo = all_funcs[cand]
        cls_name = cinfo["cls"]
        if cls_name is None:
            continue
        cand_rel = str(cinfo["rel"])
        if str(cls_name).startswith("_") and cand_rel != caller_rel:
            cand_mod = _callsites.module_name_from_rel(cand_rel)
            if cls_name not in local_imports and not any(
                imp == cand_mod or imp.startswith(cand_mod + ".") for imp in imported_modules
            ):
                continue
        filtered.append(cand)
    return filtered


class TypeResolver:
    """全仓轻量级 AST 类型索引与接收者消解器。"""

    def __init__(
        self,
        parsed_by_rel: Mapping[str, ParsedSource],
        all_funcs: Dict[str, Dict[str, Any]],
        *,
        binding_index: _callsites.ModuleBindingIndex,
        node_to_qual: Dict[int, str],
        scoped_sites: Dict[str, _callsites.ScopedSites],
    ) -> None:
        self.parsed_by_rel = parsed_by_rel
        self.all_funcs = all_funcs
        self.binding_index = binding_index
        self.node_to_qual = node_to_qual
        self.scoped_sites = scoped_sites
        self.type_checking_imports: Dict[str, Dict[str, _callsites.BindingAtom]] = {}
        self.all_classes: Set[str] = set()
        self.class_bases: Dict[str, List[Tuple[str, ...]]] = defaultdict(list)
        self.class_members: Dict[str, Dict[str, Tuple[ClassMember, ...]]] = defaultdict(dict)
        self.instance_attr_types: Dict[str, Dict[str, FrozenSet[str]]] = defaultdict(dict)
        self.instance_attr_names: Dict[str, Set[str]] = defaultdict(set)
        self._class_nodes: Dict[str, Tuple[str, ast.ClassDef]] = {}
        self._indexed_classes: Set[str] = set()
        self._indexing_classes: Set[str] = set()
        self._dataclass_classes: Set[str] = set()
        self._dataclass_fields_raw: Dict[str, List[_DataclassField]] = defaultdict(list)
        self._self_assigned_attr_types: Dict[str, Dict[str, FrozenSet[str]]] = defaultdict(dict)
        self._module_defaultdict_types: Dict[str, Dict[str, FrozenSet[str]]] = defaultdict(dict)
        self._mros_cache: Dict[str, Tuple[Tuple[str, ...], ...]] = {}
        self._subclasses_by_base: Dict[str, Set[str]] = defaultdict(set)
        self.func_return_class: Dict[str, str] = {}
        self.inferred_param_types: Dict[str, Dict[str, str]] = defaultdict(dict)
        self.inferred_receiver_classes: Dict[str, Set[str]] = defaultdict(set)
        self.property_names: Set[str] = set()
        self._final_type_memo: Optional[_TypeMemo] = None
        self._type_exc_acc_stack: List[_TypeExcAcc] = []
        self._type_may_raise_stack: List[_TypeMayRaiseAcc] = []
        self._classmethod_scopes: Set[_callsites.LexicalScope] = {
            self._function_scope(info)
            for info in self.all_funcs.values()
            if info["cls"] and not info["nested"] and _is_classmethod(info["node"])
        }
        self._collect_type_checking_imports()
        self._build_class_index()
        self._build_subclass_index()
        self._scan_returns_and_self_attrs()
        self._propagate_interprocedural_types()

    def _is_external(self, atom: _callsites.BindingAtom) -> bool:
        return _is_external_atom(atom, self.binding_index.known_modules)

    def _collect_type_checking_imports(self) -> None:
        indexed_rels = self.binding_index.indexed_rels
        root_heads = self.binding_index.root_heads
        for rel, parsed in self.parsed_by_rel.items():
            tc_map: Dict[str, _callsites.BindingAtom] = {}
            _collect_tc_imports_from_stmts(parsed.tree.body, rel, parsed.tc_ifs, tc_map, indexed_rels, root_heads)
            if tc_map:
                self.type_checking_imports[rel] = tc_map

    def _base_slot_candidates(
        self,
        rel: str,
        base_expr: ast.expr,
        mod_scope: _callsites.LexicalScope,
    ) -> Tuple[str, ...]:
        stripped = _strip_base_expr(base_expr)
        if isinstance(stripped, ast.IfExp):
            left = self._base_slot_candidates(rel, stripped.body, mod_scope)
            right = self._base_slot_candidates(rel, stripped.orelse, mod_scope)
            return tuple(dict.fromkeys((*left, *right)))
        atoms = self.binding_index.resolve_expr_atoms(rel, stripped, mod_scope)
        cls_targets = [a.target for a in atoms if a.kind == "class" and a.target in self.all_classes]
        return tuple(dict.fromkeys(cls_targets))

    def _build_class_index(self) -> None:
        class_nodes: List[Tuple[str, str, ast.ClassDef]] = []
        for rel, parsed in self.parsed_by_rel.items():
            class_labels = _callsites.collect_class_labels(parsed.tree, parsed.tc_ifs)
            for node in _callsites.iter_runtime_stmts(parsed.tree.body, parsed.tc_ifs):
                if isinstance(node, ast.ClassDef):
                    ckey = f"{rel}::{class_labels[id(node)]}"
                    self.all_classes.add(ckey)
                    self._class_nodes[ckey] = (rel, node)
                    class_nodes.append((rel, ckey, node))
        for rel, ckey, node in class_nodes:
            mod_scope = self.binding_index.module_scopes[rel][id(self.parsed_by_rel[rel].tree)]
            for base in node.bases:
                cands = self._base_slot_candidates(rel, base, mod_scope)
                if cands:
                    self.class_bases[ckey].append(cands)
        for _rel, ckey, _node in class_nodes:
            self._ensure_class_indexed(ckey)

    def _ensure_class_indexed(self, ckey: str) -> None:
        if ckey in self._indexed_classes or ckey in self._indexing_classes:
            return
        rel, node = self._class_nodes[ckey]
        self._indexing_classes.add(ckey)
        try:
            for mro in self._class_mros(ckey):
                for base in mro[1:]:
                    self._ensure_class_indexed(base)
            cscope = self.binding_index.module_scopes[rel][id(node)]
            self._index_class_body(rel, ckey, node, cscope)
        finally:
            self._indexing_classes.discard(ckey)
            self._indexed_classes.add(ckey)

    def _build_subclass_index(self) -> None:
        for ckey in self.all_classes:
            for mro in self._class_mros(ckey):
                for base in mro:
                    self._subclasses_by_base[base].add(ckey)

    def _index_class_body(
        self,
        rel: str,
        ckey: str,
        class_node: ast.ClassDef,
        cscope: _callsites.LexicalScope,
    ) -> None:
        members = self.class_members[ckey]
        tc_ifs = self.parsed_by_rel[rel].tc_ifs
        body_stmts = list(_callsites.iter_runtime_stmts(class_node.body, tc_ifs))
        is_dc, dc_generates_init = _dataclass_decorator_info(class_node)
        has_custom_init = any(
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "__init__" for item in body_stmts
        )
        dc_with_gen_init = is_dc and dc_generates_init and not has_custom_init
        if dc_with_gen_init:
            self._dataclass_classes.add(ckey)
        for item in body_stmts:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = self.node_to_qual.get(id(item))
                if _is_property_node(item):
                    members[item.name] = (ClassMember("property", qual=qual),)
                    self.property_names.add(item.name)
                elif (
                    _is_property_accessor_node(item)
                    and item.name in members
                    and all(m.kind == "property" for m in members[item.name])
                ):
                    continue
                else:
                    members[item.name] = (ClassMember("method", qual=qual),)
            elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                name = item.target.id
                outer_ann = _annotation_outer_name(item.annotation)
                init_flag, default_expr, factory_expr = _parse_dataclass_field_call(item.value)
                fac = _callsites.receiver_text(factory_expr) if factory_expr is not None else ""
                ann_cls = self._resolve_annotation_name(
                    rel, _unwrap_annotation(item.annotation), cscope, def_node=class_node
                )
                if is_dc and outer_ann != "ClassVar":
                    is_init_var = outer_ann == "InitVar"
                    fac_cls = self._resolve_annotation_name(rel, fac, cscope, def_node=class_node) if fac else None
                    self._dataclass_fields_raw[ckey].append(
                        _DataclassField(
                            rel=rel,
                            name=name,
                            init=init_flag,
                            is_init_var=is_init_var,
                            ann_type=ann_cls,
                            default_expr=default_expr,
                            factory_expr=factory_expr,
                            factory_type=fac_cls,
                            cscope=cscope,
                        )
                    )
                    if not is_init_var:
                        self.instance_attr_names[ckey].add(name)
                        if dc_with_gen_init:
                            members[name] = (ClassMember("attr", attr_types=frozenset()),)
                            if ann_cls and factory_expr is None and default_expr is None:
                                self.instance_attr_types[ckey][name] = frozenset((ann_cls,))
                        else:
                            rcls = fac_cls or ann_cls
                            if rcls:
                                self.instance_attr_types[ckey][name] = frozenset((rcls,))
                            if default_expr is not None:
                                rhs_members = self._class_body_rhs_members(rel, default_expr, members, cscope, rcls)
                                members[name] = rhs_members
                                if any(m.kind == "property" for m in rhs_members):
                                    self.property_names.add(name)
                                attr_types = frozenset().union(*(m.attr_types for m in rhs_members if m.kind == "attr"))
                                if attr_types:
                                    self.instance_attr_types[ckey][name] = attr_types
                            elif factory_expr is not None:
                                members[name] = (ClassMember("attr", attr_types=frozenset()),)
                else:
                    self.instance_attr_names[ckey].add(name)
                    rcls = self._resolve_annotation_name(rel, fac, cscope, def_node=class_node) if fac else None
                    if not rcls:
                        rcls = ann_cls
                    if rcls:
                        self.instance_attr_types[ckey][name] = frozenset((rcls,))
                    if item.value is not None:
                        rhs_members = self._class_body_rhs_members(rel, item.value, members, cscope, rcls)
                        members[name] = rhs_members
                        if any(m.kind == "property" for m in rhs_members):
                            self.property_names.add(name)
                        attr_types = frozenset().union(*(m.attr_types for m in rhs_members if m.kind == "attr"))
                        if attr_types:
                            self.instance_attr_types[ckey][name] = attr_types
            elif isinstance(item, ast.Assign):
                fac = _extract_dataclass_default_factory(item.value)
                fac_cls = self._resolve_annotation_name(rel, fac, cscope, def_node=class_node) if fac else None
                rhs_members = self._class_body_rhs_members(rel, item.value, members, cscope, fac_cls)
                for tgt in item.targets:
                    if isinstance(tgt, ast.Name):
                        members[tgt.id] = rhs_members
                        if any(m.kind == "property" for m in rhs_members):
                            self.property_names.add(tgt.id)
                        if any(m.kind == "attr" for m in rhs_members):
                            self.instance_attr_names[ckey].add(tgt.id)
                            attr_types = frozenset().union(*(m.attr_types for m in rhs_members if m.kind == "attr"))
                            if attr_types:
                                self.instance_attr_types[ckey][tgt.id] = attr_types
            elif isinstance(item, ast.Delete):
                for tgt in item.targets:
                    if isinstance(tgt, ast.Name):
                        members.pop(tgt.id, None)

    def _bind_class_attr_member(self, bcls: str, member: ClassMember) -> ClassMember:
        """解析跨类读取 ``bcls.attr`` 时的描述符绑定语义（``@classmethod`` 固定绑定到读取类 ``bcls``）。"""
        if member.kind == "method" and member.qual:
            tinfo = self.all_funcs.get(member.qual)
            if tinfo is not None and _is_classmethod(tinfo["node"]):
                return ClassMember("bound_classmethod", qual=member.qual, bound_cls=bcls)
        return member

    def _class_body_rhs_members(
        self,
        rel: str,
        expr: ast.expr,
        members: Dict[str, Tuple[ClassMember, ...]],
        cscope: _callsites.LexicalScope,
        fallback_type: Optional[str],
    ) -> Tuple[ClassMember, ...]:
        fallback_set = frozenset((fallback_type,)) if fallback_type else frozenset()
        if isinstance(expr, ast.IfExp):
            left = self._class_body_rhs_members(rel, expr.body, members, cscope, fallback_type)
            right = self._class_body_rhs_members(rel, expr.orelse, members, cscope, fallback_type)
            return tuple(dict.fromkeys((*left, *right)))
        if isinstance(expr, ast.Name):
            if expr.id in members:
                return members[expr.id]
            atoms = self.binding_index.resolve_name_node(rel, expr, cscope)
            func_targets = [a.target for a in atoms if a.kind == "func"]
            if func_targets and len(func_targets) == len(atoms):
                return tuple(dict.fromkeys(ClassMember("method", qual=q) for q in func_targets))
            return (ClassMember("attr", attr_types=fallback_set),)
        if isinstance(expr, ast.Attribute):
            atoms = self.binding_index.resolve_expr_atoms(rel, expr, cscope)
            func_targets = [a.target for a in atoms if a.kind == "func"]
            if func_targets and len(func_targets) == len(atoms):
                return tuple(dict.fromkeys(ClassMember("method", qual=q) for q in func_targets))
            base_atoms = self.binding_index.resolve_expr_atoms(rel, expr.value, cscope)
            base_cls = [a.target for a in base_atoms if a.kind == "class" and a.target in self.all_classes]
            if base_cls and len(base_cls) == len(base_atoms):
                resolved_members: List[ClassMember] = []
                for bcls in base_cls:
                    self._ensure_class_indexed(bcls)
                    for m in self.lookup_members(bcls, expr.attr):
                        bound_m = self._bind_class_attr_member(bcls, m)
                        if bound_m not in resolved_members:
                            resolved_members.append(bound_m)
                if resolved_members:
                    if all(m.kind == "attr" for m in resolved_members):
                        merged_types = frozenset().union(*(m.attr_types for m in resolved_members))
                        return (ClassMember("attr", attr_types=merged_types or fallback_set),)
                    return tuple(resolved_members)
            return (ClassMember("attr", attr_types=fallback_set),)
        if isinstance(expr, ast.Call):
            if fallback_set:
                return (ClassMember("attr", attr_types=fallback_set),)
            cset = self._call_expr_classes(rel, None, expr, {}, cscope, cscope)
            return (ClassMember("attr", attr_types=cset),)
        if isinstance(expr, (ast.List, ast.Dict, ast.Set, ast.Tuple)):
            return (ClassMember("attr", attr_types=frozenset((BUILTIN_TYPE_TAG,))),)
        if isinstance(expr, ast.Constant) and isinstance(expr.value, (str, bytes, int, float, bool)):
            return (ClassMember("attr", attr_types=frozenset((BUILTIN_TYPE_TAG,))),)
        return (ClassMember("attr", attr_types=fallback_set),)

    def _class_mros(self, ckey: str) -> Tuple[Tuple[str, ...], ...]:
        cached = self._mros_cache.get(ckey)
        if cached is not None:
            return cached
        mros = self._compute_c3_mros(ckey, frozenset())
        self._mros_cache[ckey] = mros
        return mros

    def _compute_c3_mros(self, ckey: str, visiting: FrozenSet[str]) -> Tuple[Tuple[str, ...], ...]:
        if ckey in visiting:
            return ()
        base_slots = self.class_bases.get(ckey, [])
        if not base_slots:
            return ((ckey,),)
        next_visiting = visiting | {ckey}
        valid_mros: List[Tuple[str, ...]] = []
        seen: Set[Tuple[str, ...]] = set()
        for branch_idx, concrete_bases in enumerate(itertools.product(*base_slots)):
            if branch_idx >= _MAX_MRO_BRANCHES:
                break
            if ckey in concrete_bases or len(set(concrete_bases)) != len(concrete_bases):
                continue
            per_base_mros: List[Tuple[Tuple[str, ...], ...]] = []
            ok = True
            for base in concrete_bases:
                bmros = self._compute_c3_mros(base, next_visiting)
                if not bmros:
                    ok = False
                    break
                per_base_mros.append(bmros)
            if not ok:
                continue
            for combo_idx, base_mro_combo in enumerate(itertools.product(*per_base_mros)):
                if combo_idx >= _MAX_MRO_BRANCHES:
                    break
                merged = _c3_merge(ckey, base_mro_combo, concrete_bases)
                if merged is not None and merged not in seen:
                    seen.add(merged)
                    valid_mros.append(merged)
        return tuple(valid_mros)

    def _is_subclass(self, child: str, parent: str) -> bool:
        return any(parent in mro for mro in self._class_mros(child))

    def _common_class(self, classes: Set[str]) -> Optional[str]:
        dd_tags = [c for c in classes if c and c.startswith(_DEFAULTDICT_PREFIX)]
        first_party = [c for c in classes if c and not _is_builtin_like(c)]
        if not first_party:
            if len(dd_tags) == 1 and BUILTIN_TYPE_TAG not in classes:
                return dd_tags[0]
            if dd_tags or BUILTIN_TYPE_TAG in classes:
                return BUILTIN_TYPE_TAG
            return None
        if len(first_party) == 1:
            return first_party[0]
        for candidate in first_party:
            if all(self._is_subclass(other, candidate) for other in first_party):
                return candidate
        return None

    def lookup_members(
        self,
        ckey: str,
        name: str,
        *,
        start_after: Optional[str] = None,
    ) -> List[ClassMember]:
        """沿每条合法 C3 MRO 返回首个定义该成员的类成员并去重合并。"""
        out: List[ClassMember] = []
        seen: Set[ClassMember] = set()
        for mro in self._class_mros(ckey):
            if start_after is not None:
                if start_after not in mro:
                    continue
                chain = mro[mro.index(start_after) + 1 :]
            else:
                chain = mro
            for cur in chain:
                cur_members = self.class_members.get(cur, {}).get(name)
                if cur_members:
                    for member in cur_members:
                        if member not in seen:
                            seen.add(member)
                            out.append(member)
                    break
        return out

    def _inheriting_classes_for_method(
        self,
        current_cls: str,
        method_name: str,
        qual: str,
    ) -> FrozenSet[str]:
        subs = self._subclasses_by_base.get(current_cls)
        if not subs:
            return frozenset((current_cls,))
        matched = {sub for sub in subs if any(member.qual == qual for member in self.lookup_members(sub, method_name))}
        return frozenset(matched) if matched else frozenset((current_cls,))

    def _lookup_attr_types(
        self,
        ckey: str,
        attr: str,
        *,
        start_after: Optional[str] = None,
        is_class_obj: bool = False,
    ) -> Set[str]:
        found: Set[str] = set()
        for mro in self._class_mros(ckey):
            if start_after is not None:
                if start_after not in mro:
                    continue
                chain = mro[mro.index(start_after) + 1 :]
            else:
                chain = mro
            for cur in chain:
                if is_class_obj and cur in self._dataclass_classes:
                    dc_field = next((f for f in self._dataclass_fields_raw.get(cur, ()) if f.name == attr), None)
                    if dc_field is not None and not dc_field.is_init_var and dc_field.default_expr is not None:
                        found.update(self._resolve_dc_default_types(dc_field))
                        break
                cur_members = self.class_members.get(cur, {}).get(attr)
                if cur_members:
                    for member in cur_members:
                        if member.kind == "property":
                            rcls = self.func_return_class.get(member.qual) if member.qual else None
                            if rcls:
                                found.add(rcls)
                        elif member.kind == "attr":
                            atypes = member.attr_types or (
                                frozenset()
                                if is_class_obj
                                else self.instance_attr_types.get(cur, {}).get(attr, frozenset())
                            )
                            found.update(atypes)
                    break
                if start_after is None and not is_class_obj:
                    inst_types = self.instance_attr_types.get(cur, {}).get(attr)
                    if inst_types:
                        found.update(inst_types)
                        break
        return found

    def _is_unshadowed_super_call(self, expr: ast.AST, scope: _callsites.LexicalScope) -> bool:
        return (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "super"
            and scope.binding_scope("super") is None
        )

    def _resolve_super_anchor_classes(
        self,
        rel: str,
        current_cls: Optional[str],
        expr: ast.expr,
        name_types: Dict[int, FrozenSet[str]],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str] = frozenset(),
    ) -> Tuple[List[str], bool]:
        """解析 ``super(anchor, ...)`` 的首参候选第一方类，并标记是否混有非第一方/未知候选。"""
        has_other = False
        classes: Set[str] = set()
        if isinstance(expr, ast.Name):
            local_t = name_types.get(id(expr))
            if local_t:
                for cls in local_t:
                    if _is_builtin_like(cls):
                        has_other = True
                    else:
                        classes.add(cls)
                return sorted(classes), has_other
            owner = scope.binding_scope(expr.id)
            if owner is None:
                return [], True
            atoms = self.binding_index.resolve_name_node(rel, expr, scope)
            if not atoms:
                return [], True
            for atom in atoms:
                if atom.kind == "class" and atom.target in self.all_classes:
                    classes.add(atom.target)
                else:
                    has_other = True
            return sorted(classes), has_other
        if isinstance(expr, ast.Attribute):
            atoms = self.binding_index.resolve_expr_atoms(rel, expr, scope)
            if atoms:
                for atom in atoms:
                    if atom.kind == "class" and atom.target in self.all_classes:
                        classes.add(atom.target)
                    else:
                        has_other = True
                return sorted(classes), has_other
        if isinstance(expr, ast.IfExp):
            l_cls, l_other = self._resolve_super_anchor_classes(
                rel, current_cls, expr.body, name_types, scope, fscope, self_types
            )
            r_cls, r_other = self._resolve_super_anchor_classes(
                rel, current_cls, expr.orelse, name_types, scope, fscope, self_types
            )
            return sorted(set(l_cls) | set(r_cls)), (l_other or r_other)
        cset = self._expr_classes(rel, current_cls, expr, name_types, scope, fscope, self_types)
        if not cset:
            return [], True
        for cls in cset:
            if _is_builtin_like(cls):
                has_other = True
            else:
                classes.add(cls)
        return sorted(classes), has_other

    def _resolve_super_pairs(
        self,
        rel: str,
        current_cls: Optional[str],
        expr: ast.Call,
        name_types: Dict[int, FrozenSet[str]],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str] = frozenset(),
    ) -> Tuple[List[Tuple[str, str]], bool]:
        """解析未遮蔽 ``super(...)`` 的可证 ``(recv_cls, anchor_cls)`` 组合及未知候选标记。"""
        if expr.keywords or any(isinstance(arg, ast.Starred) for arg in expr.args):
            return [], True
        if len(expr.args) == 0:
            if current_cls and current_cls in self.all_classes:
                recv_pool = sorted(c for c in self_types if not _is_builtin_like(c)) or [current_cls]
                valid = [
                    (rcls, current_cls)
                    for rcls in recv_pool
                    if any(current_cls in mro for mro in self._class_mros(rcls))
                ]
                return valid, any(_is_builtin_like(c) for c in self_types)
            return [], False
        if len(expr.args) != 2:
            return [], False
        anchor_expr, recv_expr = expr.args
        anchor_fp, anchor_other = self._resolve_super_anchor_classes(
            rel, current_cls, anchor_expr, name_types, scope, fscope, self_types
        )
        recv_classes = self._expr_classes(rel, current_cls, recv_expr, name_types, scope, fscope, self_types)
        recv_other = any(_is_builtin_like(c) for c in recv_classes) or not recv_classes
        recv_fp = sorted(c for c in recv_classes if not _is_builtin_like(c))
        valid_pairs: List[Tuple[str, str]] = []
        for rcls in recv_fp:
            mros = self._class_mros(rcls)
            for acls in anchor_fp:
                if any(acls in mro for mro in mros):
                    valid_pairs.append((rcls, acls))
        has_unknown = anchor_other or recv_other
        return valid_pairs, has_unknown

    def _has_instance_attr(self, ckey: str, attr: str) -> bool:
        for mro in self._class_mros(ckey):
            for cur in mro:
                if attr in self.instance_attr_names.get(cur, set()):
                    return True
        return False

    def _resolve_annotation_name(
        self,
        rel: str,
        raw_name: str,
        scope: _callsites.LexicalScope,
        *,
        def_node: Optional[ast.AST] = None,
    ) -> Optional[str]:
        clean = raw_name.strip()
        if not clean:
            return None
        if clean.endswith("()"):
            clean = clean[:-2]
        parts = [p for p in clean.split(".") if p]
        if not parts:
            return None
        head = parts[0]
        if def_node is not None:
            atoms = self.binding_index.resolve_at_def(def_node, head, scope)
        else:
            atoms = self.binding_index.resolve_in_scope(head, scope)
        if not atoms:
            tc_atom = self.type_checking_imports.get(rel, {}).get(head)
            if tc_atom is not None:
                atoms = self.binding_index.resolve_atoms(frozenset((tc_atom,)))
        for part in parts[1:]:
            next_atoms: Set[_callsites.BindingAtom] = set()
            for atom in atoms:
                if atom.kind == "import_module":
                    next_atoms.update(self.binding_index.resolve_module_attr(atom.target, part))
            atoms = frozenset(next_atoms)
        cls_targets = [a.target for a in atoms if a.kind == "class" and a.target in self.all_classes]
        if len(cls_targets) == 1:
            return cls_targets[0]
        short = parts[-1]
        if short in BUILTIN_ANNOTATIONS or short in BUILTIN_CONSTRUCTORS:
            return BUILTIN_TYPE_TAG
        if atoms and all(self._is_external(a) for a in atoms):
            return BUILTIN_TYPE_TAG
        return None

    def _function_scope(self, info: Dict[str, Any]) -> _callsites.LexicalScope:
        return self.binding_index.module_scopes[info["rel"]][id(info["node"])]

    def _self_param_name(self, fnode: ast.AST, is_method: bool) -> Optional[str]:
        if not is_method or not isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef)) or _is_staticmethod(fnode):
            return None
        pos_args = list(fnode.args.posonlyargs) + list(fnode.args.args)
        if pos_args and pos_args[0].arg in ("self", "cls"):
            return pos_args[0].arg
        return None

    def _self_receiver_types(
        self,
        qual: str,
        current_cls: Optional[str],
        is_method: bool,
        *,
        for_propagation: bool,
    ) -> FrozenSet[str]:
        if not is_method or not current_cls:
            return frozenset()
        observed = self.inferred_receiver_classes.get(qual)
        if observed:
            return frozenset(observed)
        if for_propagation:
            return frozenset((current_cls,))
        return self._inheriting_classes_for_method(current_cls, self.all_funcs[qual]["name"], qual)

    def _param_type_env(
        self,
        rel: str,
        fnode: ast.AST,
        fscope: _callsites.LexicalScope,
        qual: str,
        current_cls: Optional[str],
        is_method: bool,
        *,
        for_propagation: bool = False,
    ) -> TypeEnv:
        if not isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return {}
        pos_args = list(fnode.args.posonlyargs) + list(fnode.args.args)
        all_args = pos_args + list(fnode.args.kwonlyargs)
        out: TypeEnv = {}
        inferred = self.inferred_param_types.get(qual, {})
        self_param = self._self_param_name(fnode, is_method)
        if self_param is not None and current_cls:
            out[self_param] = self._self_receiver_types(qual, current_cls, is_method, for_propagation=for_propagation)
        ann_scope = fscope.parent or fscope
        for arg in all_args:
            if arg.arg == self_param:
                continue
            if arg.annotation is not None:
                rcls = self._resolve_annotation_name(rel, _unwrap_annotation(arg.annotation), ann_scope, def_node=fnode)
                if rcls:
                    out[arg.arg] = frozenset((rcls,))
                    continue
            if arg.arg in inferred:
                out[arg.arg] = frozenset((inferred[arg.arg],))
        return out

    def _nested_targets_from_expr(
        self,
        rel: str,
        expr: ast.AST,
        scope: _callsites.LexicalScope,
    ) -> List[str]:
        if isinstance(expr, ast.Lambda):
            lqual = self.node_to_qual.get(id(expr))
            if lqual and lqual in self.all_funcs and self.all_funcs[lqual]["parent"]:
                return [lqual]
            return []
        if isinstance(expr, ast.Name):
            atoms = self.binding_index.resolve_name_node(rel, expr, scope)
            return [
                atom.target
                for atom in atoms
                if atom.kind == "func" and atom.target in self.all_funcs and self.all_funcs[atom.target]["parent"]
            ]
        return []

    def _nested_lazy_targets(self, rel: str, expr: ast.expr, scope: _callsites.LexicalScope) -> List[str]:
        return [
            qual
            for qual in self.binding_index.lazy_callbacks_of_expr(rel, expr, scope)
            if qual in self.all_funcs and self.all_funcs[qual]["parent"]
        ]

    def _deliver_nested_types(
        self,
        targets: Sequence[str],
        env: Mapping[str, FrozenSet[str]],
        memo: _TypeMemo,
        *,
        is_escape: bool,
    ) -> None:
        if not targets:
            return
        for tqual in targets:
            tscope = self._function_scope(self.all_funcs[tqual])
            filtered: TypeEnv = {}
            for name, types in env.items():
                if not types:
                    continue
                owner = tscope.binding_scope(name)
                if owner is not None and owner is not tscope and owner.kind != _callsites.SCOPE_MODULE:
                    filtered[name] = types
            if is_escape:
                memo.nested_escaped.add(tqual)
                _merge_type_env_into(memo.nested_escape_env[tqual], filtered)
            else:
                _merge_type_env_into(memo.nested_call_env[tqual], filtered)

    def _compute_function_types(
        self,
        info: Dict[str, Any],
        qual: str,
        memo: _TypeMemo,
    ) -> Dict[int, FrozenSet[str]]:
        if qual in memo.func_types:
            return memo.func_types[qual]
        rel = info["rel"]
        fnode = info["node"]
        fscope = self._function_scope(info)
        current_cls = f"{rel}::{info['cls']}" if info["cls"] else None
        is_method = bool(info["cls"] and not info["nested"])
        init_env = self._param_type_env(
            rel, fnode, fscope, qual, current_cls, is_method, for_propagation=memo.for_propagation
        )
        self_types = self._self_receiver_types(qual, current_cls, is_method, for_propagation=memo.for_propagation)
        parent_qual = info["parent"]
        if parent_qual and parent_qual in self.all_funcs:
            self._compute_function_types(self.all_funcs[parent_qual], parent_qual, memo)
            call_env = memo.nested_call_env.get(qual)
            if call_env and qual not in memo.nested_escaped:
                delivered_env = call_env
            else:
                delivered_env = _merge_type_envs(call_env or {}, memo.nested_escape_env.get(qual, {}))
            for name, types in delivered_env.items():
                if name not in init_env and types:
                    init_env[name] = types
        name_types: Dict[int, FrozenSet[str]] = {}
        if isinstance(fnode, ast.Lambda):
            active = {fscope: init_env}
            esc = self._record_expr_types(
                fnode.body, rel, current_cls, fscope, fscope, active, name_types, memo, self_types
            )
            esc = esc | frozenset(self._nested_targets_from_expr(rel, fnode.body, fscope))
            esc = esc | frozenset(self._nested_lazy_targets(rel, fnode.body, fscope))
            self._deliver_nested_types(sorted(esc), init_env, memo, is_escape=True)
        elif isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef)):
            res = self._transfer_type_stmts(
                fnode.body, rel, current_cls, fscope, {fscope: init_env}, name_types, memo, frozenset(), self_types
            )
            exits: List[_TypeExitRecord] = list(res.returns)
            if res.falls:
                exits.append((res.env, res.escaped))
            for exit_env, exit_escaped in exits:
                self._deliver_nested_types(sorted(exit_escaped), exit_env, memo, is_escape=True)
        memo.func_types[qual] = name_types
        return name_types

    def _classify_call_for_type_delivery(
        self,
        call: ast.Call,
        rel: str,
        current_cls: Optional[str],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        name_types: Dict[int, FrozenSet[str]],
        self_types: FrozenSet[str],
    ) -> _callsites.CallArgActions:
        callee_atoms: FrozenSet[_callsites.BindingAtom] = frozenset()
        if isinstance(call.func, (ast.Name, ast.Attribute)):
            callee_atoms = self.binding_index.resolve_expr_atoms(rel, call.func, scope)
        resolved = self._resolve_call_targets(rel, current_cls, call, name_types, scope, fscope, self_types)
        target_quals = [tqual for tqual, _rcls, _consumed, _fixed in resolved]
        pos_offsets = {tqual: consumed for tqual, _rcls, consumed, _fixed in resolved if consumed}
        has_unknown = not target_quals or any(a.kind not in ("func", "class") for a in callee_atoms)
        return _callsites.classify_call_args(
            call,
            scope,
            callee_atoms,
            target_quals,
            self.binding_index.called_param_slots,
            has_unknown_callee=has_unknown,
            pos_offsets=pos_offsets,
        )

    def _record_type_exc_point(
        self,
        fscope: _callsites.LexicalScope,
        env: TypeEnv,
        escaped: FrozenSet[str],
    ) -> None:
        if self._type_exc_acc_stack and self._type_exc_acc_stack[-1].fscope is fscope:
            self._type_exc_acc_stack[-1].merge(env, escaped)

    def _record_type_may_raise_point(
        self,
        fscope: _callsites.LexicalScope,
        env: TypeEnv,
        escaped: FrozenSet[str],
    ) -> None:
        for acc in self._type_may_raise_stack:
            if acc.fscope is fscope:
                acc.merge(env, escaped)

    def _cm_may_suppress(
        self,
        rel: str,
        current_cls: Optional[str],
        context_expr: ast.expr,
        is_async: bool,
        name_types: Dict[int, FrozenSet[str]],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str],
    ) -> bool:
        exit_name = "__aexit__" if is_async else "__exit__"
        cm_classes = self._expr_classes(rel, current_cls, context_expr, name_types, scope, fscope, self_types)
        if not cm_classes or any(_is_builtin_like(c) for c in cm_classes):
            return True
        for cls in cm_classes:
            members = self.lookup_members(cls, exit_name)
            if not members:
                return True
            for member in members:
                if (
                    member.kind not in ("method", "bound_classmethod")
                    or not member.qual
                    or member.qual not in self.all_funcs
                ):
                    return True
                info = self.all_funcs[member.qual]
                if not _callsites.func_always_returns_falsy(info["node"], self.parsed_by_rel[info["rel"]].tc_ifs):
                    return True
        return False

    def _record_expr_types(
        self,
        node: ast.AST,
        rel: str,
        current_cls: Optional[str],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        active: Dict[_callsites.LexicalScope, TypeEnv],
        name_types: Dict[int, FrozenSet[str]],
        memo: _TypeMemo,
        self_types: FrozenSet[str] = frozenset(),
    ) -> FrozenSet[str]:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            return frozenset()
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                owner = scope.binding_scope(node.id)
                if owner is None:
                    return frozenset()
                if owner in active:
                    tset = active[owner].get(node.id, frozenset())
                elif owner is not fscope and owner.kind != _callsites.SCOPE_MODULE and fscope in active:
                    tset = active[fscope].get(node.id, frozenset())
                else:
                    return frozenset()
                if tset:
                    prev = name_types.get(id(node), frozenset())
                    name_types[id(node)] = prev | tset
            return frozenset()
        if isinstance(node, _COMPREHENSION_NODES):
            esc = set(
                self._record_expr_types(
                    node.generators[0].iter, rel, current_cls, scope, fscope, active, name_types, memo, self_types
                )
            )
            self._deliver_nested_types(
                self._nested_lazy_targets(rel, node.generators[0].iter, scope),
                active[fscope],
                memo,
                is_escape=False,
            )
            comp_scope = self.binding_index.module_scopes[rel][id(node)]
            comp_active = dict(active)
            comp_active[comp_scope] = {}
            for index, generator in enumerate(node.generators):
                if index:
                    esc.update(
                        self._record_expr_types(
                            generator.iter,
                            rel,
                            current_cls,
                            comp_scope,
                            fscope,
                            comp_active,
                            name_types,
                            memo,
                            self_types,
                        )
                    )
                    self._deliver_nested_types(
                        self._nested_lazy_targets(rel, generator.iter, comp_scope),
                        active[fscope],
                        memo,
                        is_escape=False,
                    )
                for tname in _extract_target_names(generator.target):
                    comp_active[comp_scope][tname] = frozenset()
                for cond in generator.ifs:
                    esc.update(
                        self._record_expr_types(
                            cond, rel, current_cls, comp_scope, fscope, comp_active, name_types, memo, self_types
                        )
                    )
            if isinstance(node, ast.DictComp):
                esc.update(
                    self._record_expr_types(
                        node.key, rel, current_cls, comp_scope, fscope, comp_active, name_types, memo, self_types
                    )
                )
                esc.update(
                    self._record_expr_types(
                        node.value, rel, current_cls, comp_scope, fscope, comp_active, name_types, memo, self_types
                    )
                )
            else:
                esc.update(
                    self._record_expr_types(
                        node.elt, rel, current_cls, comp_scope, fscope, comp_active, name_types, memo, self_types
                    )
                )
            return frozenset(esc)
        if isinstance(node, ast.NamedExpr):
            if _callsites.expr_may_raise(node.value):
                self._record_type_may_raise_point(fscope, active[fscope], frozenset())
            esc = self._record_expr_types(
                node.value, rel, current_cls, scope, fscope, active, name_types, memo, self_types
            )
            owner = scope.binding_scope(node.target.id)
            if owner in active:
                val_types = self._expr_classes(rel, current_cls, node.value, name_types, scope, fscope, self_types)
                prev = active[owner].get(node.target.id, frozenset())
                active[owner][node.target.id] = prev | val_types
                if owner is fscope:
                    self._record_type_exc_point(fscope, active[fscope], esc)
            return esc
        if isinstance(node, ast.IfExp):
            esc = set(
                self._record_expr_types(
                    node.test, rel, current_cls, scope, fscope, active, name_types, memo, self_types
                )
            )
            pre = dict(active[fscope])
            left_active = dict(active)
            left_active[fscope] = dict(pre)
            esc.update(
                self._record_expr_types(
                    node.body, rel, current_cls, scope, fscope, left_active, name_types, memo, self_types
                )
            )
            right_active = dict(active)
            right_active[fscope] = dict(pre)
            esc.update(
                self._record_expr_types(
                    node.orelse, rel, current_cls, scope, fscope, right_active, name_types, memo, self_types
                )
            )
            active[fscope] = _merge_type_envs(left_active[fscope], right_active[fscope])
            return frozenset(esc)
        if isinstance(node, ast.BoolOp):
            esc = set(
                self._record_expr_types(
                    node.values[0], rel, current_cls, scope, fscope, active, name_types, memo, self_types
                )
            )
            merged = dict(active[fscope])
            cur_active = dict(active)
            cur_active[fscope] = dict(merged)
            for val in node.values[1:]:
                esc.update(
                    self._record_expr_types(
                        val, rel, current_cls, scope, fscope, cur_active, name_types, memo, self_types
                    )
                )
                merged = _merge_type_envs(merged, cur_active[fscope])
            active[fscope] = merged
            return frozenset(esc)
        if isinstance(node, ast.Call):
            esc = set(
                self._record_expr_types(
                    node.func, rel, current_cls, scope, fscope, active, name_types, memo, self_types
                )
            )
            for arg in node.args:
                esc.update(
                    self._record_expr_types(arg, rel, current_cls, scope, fscope, active, name_types, memo, self_types)
                )
            for kw in node.keywords:
                esc.update(
                    self._record_expr_types(
                        kw.value, rel, current_cls, scope, fscope, active, name_types, memo, self_types
                    )
                )
            cur_env = active[fscope]
            self._deliver_nested_types(
                self._nested_targets_from_expr(rel, node.func, scope), cur_env, memo, is_escape=False
            )
            actions = self._classify_call_for_type_delivery(
                node, rel, current_cls, scope, fscope, name_types, self_types
            )
            for expr in actions.sync_callbacks:
                self._deliver_nested_types(
                    self._nested_targets_from_expr(rel, expr, scope), cur_env, memo, is_escape=False
                )
            for expr in actions.consumed_iters:
                self._deliver_nested_types(self._nested_lazy_targets(rel, expr, scope), cur_env, memo, is_escape=False)
            for expr in actions.escaped:
                esc.update(self._nested_targets_from_expr(rel, expr, scope))
                esc.update(self._nested_lazy_targets(rel, expr, scope))
            return frozenset(esc)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            esc = set()
            for elt in node.elts:
                if isinstance(elt, ast.Starred):
                    esc.update(
                        self._record_expr_types(
                            elt.value, rel, current_cls, scope, fscope, active, name_types, memo, self_types
                        )
                    )
                    self._deliver_nested_types(
                        self._nested_lazy_targets(rel, elt.value, scope), active[fscope], memo, is_escape=False
                    )
                else:
                    esc.update(
                        self._record_expr_types(
                            elt, rel, current_cls, scope, fscope, active, name_types, memo, self_types
                        )
                    )
                    esc.update(self._nested_targets_from_expr(rel, elt, scope))
                    esc.update(self._nested_lazy_targets(rel, elt, scope))
            return frozenset(esc)
        if isinstance(node, ast.Dict):
            esc = set()
            for key in node.keys:
                if key is not None:
                    esc.update(
                        self._record_expr_types(
                            key, rel, current_cls, scope, fscope, active, name_types, memo, self_types
                        )
                    )
            for val in node.values:
                esc.update(
                    self._record_expr_types(val, rel, current_cls, scope, fscope, active, name_types, memo, self_types)
                )
                esc.update(self._nested_targets_from_expr(rel, val, scope))
                esc.update(self._nested_lazy_targets(rel, val, scope))
            return frozenset(esc)
        esc = set()
        for child in ast.iter_child_nodes(node):
            esc.update(
                self._record_expr_types(child, rel, current_cls, scope, fscope, active, name_types, memo, self_types)
            )
        return frozenset(esc)

    def _transfer_type_stmts(
        self,
        stmts: Sequence[ast.stmt],
        rel: str,
        current_cls: Optional[str],
        fscope: _callsites.LexicalScope,
        active: Dict[_callsites.LexicalScope, TypeEnv],
        name_types: Dict[int, FrozenSet[str]],
        memo: _TypeMemo,
        escaped: FrozenSet[str],
        self_types: FrozenSet[str] = frozenset(),
    ) -> _TypeFlowResult:
        env = dict(active[fscope])
        cur_active = dict(active)
        cur_active[fscope] = env
        cur_escaped = escaped
        breaks: List[_TypeExitRecord] = []
        continues: List[_TypeExitRecord] = []
        returns: List[_TypeExitRecord] = []
        raises: List[_TypeExitRecord] = []
        for stmt in stmts:
            self._record_type_exc_point(fscope, env, cur_escaped)
            res = self._transfer_type_stmt(
                stmt, rel, current_cls, fscope, cur_active, name_types, memo, cur_escaped, self_types
            )
            breaks.extend(res.breaks)
            continues.extend(res.continues)
            returns.extend(res.returns)
            raises.extend(res.raises)
            for r_env, r_escaped in res.raises:
                self._record_type_exc_point(fscope, r_env, r_escaped)
            cur_active[fscope] = res.env
            env = res.env
            cur_escaped = res.escaped
            self._record_type_exc_point(fscope, env, cur_escaped)
            if not res.falls:
                return _TypeFlowResult(env, False, cur_escaped, breaks, continues, returns, raises)
        return _TypeFlowResult(env, True, cur_escaped, breaks, continues, returns, raises)

    def _type_ok(self, env: TypeEnv, escaped: FrozenSet[str]) -> _TypeFlowResult:
        return _TypeFlowResult(env, True, escaped, [], [], [], [])

    def _transfer_type_stmt(
        self,
        stmt: ast.stmt,
        rel: str,
        current_cls: Optional[str],
        fscope: _callsites.LexicalScope,
        active: Dict[_callsites.LexicalScope, TypeEnv],
        name_types: Dict[int, FrozenSet[str]],
        memo: _TypeMemo,
        escaped: FrozenSet[str],
        self_types: FrozenSet[str],
    ) -> _TypeFlowResult:
        env = active[fscope]
        if isinstance(stmt, ast.Assign):
            if _callsites.expr_may_raise(stmt.value):
                self._record_type_may_raise_point(fscope, active[fscope], escaped)
            escaped = escaped | self._record_expr_types(
                stmt.value, rel, current_cls, fscope, fscope, active, name_types, memo, self_types
            )
            val_types = self._expr_classes(rel, current_cls, stmt.value, name_types, fscope, fscope, self_types)
            rhs_elt_types: Optional[List[FrozenSet[str]]] = None
            if isinstance(stmt.value, (ast.Tuple, ast.List)) and not any(
                isinstance(e, ast.Starred) for e in stmt.value.elts
            ):
                rhs_elt_types = [
                    self._expr_classes(rel, current_cls, e, name_types, fscope, fscope, self_types)
                    for e in stmt.value.elts
                ]
            nested_rhs = frozenset(self._nested_targets_from_expr(rel, stmt.value, fscope)) | frozenset(
                self._nested_lazy_targets(rel, stmt.value, fscope)
            )
            for tgt in stmt.targets:
                if _callsites.assign_target_may_raise(tgt, stmt.value):
                    self._record_type_may_raise_point(fscope, active[fscope], escaped)
                if isinstance(tgt, ast.Name):
                    active[fscope][tgt.id] = val_types
                elif (
                    rhs_elt_types is not None
                    and isinstance(tgt, (ast.Tuple, ast.List))
                    and len(tgt.elts) == len(rhs_elt_types)
                    and all(isinstance(te, ast.Name) for te in tgt.elts)
                ):
                    for te, et in zip(tgt.elts, rhs_elt_types):
                        assert isinstance(te, ast.Name)
                        active[fscope][te.id] = et
                else:
                    escaped = escaped | self._record_expr_types(
                        tgt, rel, current_cls, fscope, fscope, active, name_types, memo, self_types
                    )
                    if isinstance(tgt, (ast.Tuple, ast.List)):
                        self._deliver_nested_types(
                            self._nested_lazy_targets(rel, stmt.value, fscope),
                            active[fscope],
                            memo,
                            is_escape=False,
                        )
                    escaped = escaped | nested_rhs
                    for tname in _extract_target_names(tgt):
                        active[fscope][tname] = frozenset()
            return self._type_ok(active[fscope], escaped)
        if isinstance(stmt, ast.AnnAssign):
            if _callsites.target_bind_may_raise(stmt.target) or (
                stmt.value is not None and _callsites.expr_may_raise(stmt.value)
            ):
                self._record_type_may_raise_point(fscope, active[fscope], escaped)
            if stmt.value is not None:
                escaped = escaped | self._record_expr_types(
                    stmt.value, rel, current_cls, fscope, fscope, active, name_types, memo, self_types
                )
            if isinstance(stmt.target, ast.Name):
                ann_cls = self._resolve_annotation_name(rel, _unwrap_annotation(stmt.annotation), fscope)
                if ann_cls:
                    active[fscope][stmt.target.id] = frozenset((ann_cls,))
                elif stmt.value is not None:
                    active[fscope][stmt.target.id] = self._expr_classes(
                        rel, current_cls, stmt.value, name_types, fscope, fscope, self_types
                    )
            else:
                escaped = escaped | self._record_expr_types(
                    stmt.target, rel, current_cls, fscope, fscope, active, name_types, memo, self_types
                )
                if stmt.value is not None:
                    escaped = (
                        escaped
                        | frozenset(self._nested_targets_from_expr(rel, stmt.value, fscope))
                        | frozenset(self._nested_lazy_targets(rel, stmt.value, fscope))
                    )
            return self._type_ok(active[fscope], escaped)
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            return self._transfer_type_with(
                stmt, rel, current_cls, fscope, active, name_types, memo, escaped, self_types
            )
        if isinstance(stmt, ast.If):
            tc_ifs = self.parsed_by_rel[rel].tc_ifs
            if id(stmt) in tc_ifs:
                (run_arm,) = runtime_if_branches(stmt, tc_ifs)
                return self._transfer_type_stmts(
                    run_arm, rel, current_cls, fscope, active, name_types, memo, escaped, self_types
                )
            if _callsites.expr_may_raise(stmt.test):
                self._record_type_may_raise_point(fscope, active[fscope], escaped)
            escaped = escaped | self._record_expr_types(
                stmt.test, rel, current_cls, fscope, fscope, active, name_types, memo, self_types
            )
            b_res = self._transfer_type_stmts(
                stmt.body, rel, current_cls, fscope, active, name_types, memo, escaped, self_types
            )
            e_res = self._transfer_type_stmts(
                stmt.orelse, rel, current_cls, fscope, active, name_types, memo, escaped, self_types
            )
            breaks = b_res.breaks + e_res.breaks
            continues = b_res.continues + e_res.continues
            returns = b_res.returns + e_res.returns
            raises = b_res.raises + e_res.raises
            if b_res.falls and e_res.falls:
                return _TypeFlowResult(
                    _merge_type_envs(b_res.env, e_res.env),
                    True,
                    b_res.escaped | e_res.escaped,
                    breaks,
                    continues,
                    returns,
                    raises,
                )
            if b_res.falls:
                return _TypeFlowResult(b_res.env, True, b_res.escaped, breaks, continues, returns, raises)
            if e_res.falls:
                return _TypeFlowResult(e_res.env, True, e_res.escaped, breaks, continues, returns, raises)
            return _TypeFlowResult(
                _merge_type_envs(b_res.env, e_res.env),
                False,
                b_res.escaped | e_res.escaped,
                breaks,
                continues,
                returns,
                raises,
            )
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            return self._transfer_type_for(
                stmt, rel, current_cls, fscope, active, name_types, memo, escaped, self_types
            )
        if isinstance(stmt, ast.While):
            return self._transfer_type_while(
                stmt, rel, current_cls, fscope, active, name_types, memo, escaped, self_types
            )
        if isinstance(stmt, ast.Try):
            return self._transfer_type_try(
                stmt, rel, current_cls, fscope, active, name_types, memo, escaped, self_types
            )
        if isinstance(stmt, ast.Break):
            return _TypeFlowResult(env, False, escaped, [(dict(env), escaped)], [], [], [])
        if isinstance(stmt, ast.Continue):
            return _TypeFlowResult(env, False, escaped, [], [(dict(env), escaped)], [], [])
        if isinstance(stmt, ast.Return):
            ret_esc = escaped
            if stmt.value is not None:
                ret_raises = _callsites.expr_may_raise(stmt.value)
                if ret_raises:
                    self._record_type_may_raise_point(fscope, active[fscope], ret_esc)
                ret_esc = ret_esc | self._record_expr_types(
                    stmt.value, rel, current_cls, fscope, fscope, active, name_types, memo, self_types
                )
                if ret_raises:
                    self._record_type_may_raise_point(fscope, active[fscope], ret_esc)
                ret_esc = ret_esc | frozenset(self._nested_targets_from_expr(rel, stmt.value, fscope))
                ret_esc = ret_esc | frozenset(self._nested_lazy_targets(rel, stmt.value, fscope))
            return _TypeFlowResult(active[fscope], False, ret_esc, [], [], [(dict(active[fscope]), ret_esc)], [])
        if isinstance(stmt, ast.Raise):
            self._record_type_may_raise_point(fscope, active[fscope], escaped)
            for child in ast.iter_child_nodes(stmt):
                escaped = escaped | self._record_expr_types(
                    child, rel, current_cls, fscope, fscope, active, name_types, memo, self_types
                )
            self._record_type_may_raise_point(fscope, active[fscope], escaped)
            return _TypeFlowResult(active[fscope], False, escaped, [], [], [], [(dict(active[fscope]), escaped)])
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defaults = [*stmt.args.defaults, *(v for v in stmt.args.kw_defaults if v is not None)]
            if stmt.decorator_list or any(_callsites.expr_may_raise(d) for d in defaults):
                self._record_type_may_raise_point(fscope, active[fscope], escaped)
            if stmt.decorator_list:
                nqual = self.node_to_qual.get(id(stmt))
                if nqual and nqual in self.all_funcs and self.all_funcs[nqual]["parent"]:
                    escaped = escaped | frozenset((nqual,))
            return self._type_ok(active[fscope], escaped)
        if isinstance(stmt, ast.ClassDef):
            self._record_type_may_raise_point(fscope, active[fscope], escaped)
            return self._type_ok(active[fscope], escaped)
        if isinstance(stmt, ast.Expr):
            if _callsites.expr_may_raise(stmt.value):
                self._record_type_may_raise_point(fscope, active[fscope], escaped)
            escaped = escaped | self._record_expr_types(
                stmt.value, rel, current_cls, fscope, fscope, active, name_types, memo, self_types
            )
            return self._type_ok(active[fscope], escaped)
        if not isinstance(stmt, (ast.Global, ast.Nonlocal, ast.Pass)):
            self._record_type_may_raise_point(fscope, active[fscope], escaped)
            for child in ast.iter_child_nodes(stmt):
                escaped = escaped | self._record_expr_types(
                    child, rel, current_cls, fscope, fscope, active, name_types, memo, self_types
                )
        return self._type_ok(active[fscope], escaped)

    def _transfer_type_with(
        self,
        stmt: ast.AST,
        rel: str,
        current_cls: Optional[str],
        fscope: _callsites.LexicalScope,
        active: Dict[_callsites.LexicalScope, TypeEnv],
        name_types: Dict[int, FrozenSet[str]],
        memo: _TypeMemo,
        escaped: FrozenSet[str],
        self_types: FrozenSet[str],
    ) -> _TypeFlowResult:
        assert isinstance(stmt, (ast.With, ast.AsyncWith))
        is_async = isinstance(stmt, ast.AsyncWith)
        with_acc = _TypeMayRaiseAcc(fscope)
        any_suppress = False
        for item in stmt.items:
            if any_suppress:
                with_acc.merge(active[fscope], escaped)
            self._record_type_may_raise_point(fscope, active[fscope], escaped)
            escaped = escaped | self._record_expr_types(
                item.context_expr, rel, current_cls, fscope, fscope, active, name_types, memo, self_types
            )
            if any_suppress:
                with_acc.merge(active[fscope], escaped)
            any_suppress = any_suppress or self._cm_may_suppress(
                rel, current_cls, item.context_expr, is_async, name_types, fscope, fscope, self_types
            )
            if item.optional_vars is not None:
                if _callsites.target_bind_may_raise(item.optional_vars):
                    self._record_type_may_raise_point(fscope, active[fscope], escaped)
                    if any_suppress:
                        with_acc.merge(active[fscope], escaped)
                if isinstance(item.optional_vars, ast.Name):
                    active[fscope][item.optional_vars.id] = self._expr_classes(
                        rel, current_cls, item.context_expr, name_types, fscope, fscope, self_types
                    )
                else:
                    for tname in _extract_target_names(item.optional_vars):
                        active[fscope][tname] = frozenset()
        if any_suppress:
            self._type_may_raise_stack.append(with_acc)
        try:
            body_res = self._transfer_type_stmts(
                stmt.body, rel, current_cls, fscope, active, name_types, memo, escaped, self_types
            )
        finally:
            if any_suppress:
                self._type_may_raise_stack.pop()
        if any_suppress and with_acc.env is not None:
            if body_res.falls:
                out_env = _merge_type_envs(body_res.env, with_acc.env)
                out_escaped = body_res.escaped | with_acc.escaped
            else:
                out_env = with_acc.env
                out_escaped = with_acc.escaped
            return _TypeFlowResult(
                out_env,
                True,
                out_escaped,
                body_res.breaks,
                body_res.continues,
                body_res.returns,
                body_res.raises,
            )
        return body_res

    def _transfer_type_for(
        self,
        stmt: ast.AST,
        rel: str,
        current_cls: Optional[str],
        fscope: _callsites.LexicalScope,
        active: Dict[_callsites.LexicalScope, TypeEnv],
        name_types: Dict[int, FrozenSet[str]],
        memo: _TypeMemo,
        escaped: FrozenSet[str],
        self_types: FrozenSet[str],
    ) -> _TypeFlowResult:
        assert isinstance(stmt, (ast.For, ast.AsyncFor))
        self._record_type_may_raise_point(fscope, active[fscope], escaped)
        escaped = escaped | self._record_expr_types(
            stmt.iter, rel, current_cls, fscope, fscope, active, name_types, memo, self_types
        )
        lazy_targets = self._nested_lazy_targets(rel, stmt.iter, fscope)
        cur = dict(active[fscope])
        cur_escaped = escaped
        all_breaks: List[_TypeExitRecord] = []
        all_returns: List[_TypeExitRecord] = []
        all_raises: List[_TypeExitRecord] = []

        for _ in range(_MAX_LOOP_ITERS):
            iter_active = dict(active)
            iter_active[fscope] = dict(cur)
            self._record_type_may_raise_point(fscope, iter_active[fscope], cur_escaped)
            self._deliver_nested_types(lazy_targets, iter_active[fscope], memo, is_escape=False)
            for tname in _extract_target_names(stmt.target):
                iter_active[fscope][tname] = frozenset()
            body_res = self._transfer_type_stmts(
                stmt.body, rel, current_cls, fscope, iter_active, name_types, memo, cur_escaped, self_types
            )
            all_breaks = body_res.breaks
            all_returns = body_res.returns
            all_raises = body_res.raises
            backedges: List[_TypeExitRecord] = list(body_res.continues)
            if body_res.falls:
                backedges.append((body_res.env, body_res.escaped))
            if not backedges:
                break
            nxt_env, nxt_escaped = _merge_type_exits([(cur, cur_escaped), *backedges])
            if nxt_env == cur and nxt_escaped == cur_escaped:
                break
            cur, cur_escaped = nxt_env, nxt_escaped

        out_breaks: List[_TypeExitRecord] = []
        out_continues: List[_TypeExitRecord] = []
        exits: List[_TypeExitRecord] = list(all_breaks)
        if stmt.orelse:
            e_active = dict(active)
            e_active[fscope] = dict(cur)
            e_res = self._transfer_type_stmts(
                stmt.orelse, rel, current_cls, fscope, e_active, name_types, memo, cur_escaped, self_types
            )
            out_breaks.extend(e_res.breaks)
            out_continues.extend(e_res.continues)
            all_returns.extend(e_res.returns)
            all_raises.extend(e_res.raises)
            if e_res.falls:
                exits.append((e_res.env, e_res.escaped))
        else:
            exits.append((cur, cur_escaped))

        if exits:
            out_env, out_escaped = _merge_type_exits(exits)
            return _TypeFlowResult(out_env, True, out_escaped, out_breaks, out_continues, all_returns, all_raises)
        return _TypeFlowResult(cur, False, cur_escaped, out_breaks, out_continues, all_returns, all_raises)

    def _transfer_type_while(
        self,
        stmt: ast.While,
        rel: str,
        current_cls: Optional[str],
        fscope: _callsites.LexicalScope,
        active: Dict[_callsites.LexicalScope, TypeEnv],
        name_types: Dict[int, FrozenSet[str]],
        memo: _TypeMemo,
        escaped: FrozenSet[str],
        self_types: FrozenSet[str],
    ) -> _TypeFlowResult:
        cur = dict(active[fscope])
        cur_escaped = escaped
        always_true = is_always_true_test(stmt.test)
        all_breaks: List[_TypeExitRecord] = []
        all_returns: List[_TypeExitRecord] = []
        all_raises: List[_TypeExitRecord] = []

        for _ in range(_MAX_LOOP_ITERS):
            iter_active = dict(active)
            iter_active[fscope] = dict(cur)
            if _callsites.expr_may_raise(stmt.test):
                self._record_type_may_raise_point(fscope, iter_active[fscope], cur_escaped)
            iter_esc = cur_escaped | self._record_expr_types(
                stmt.test, rel, current_cls, fscope, fscope, iter_active, name_types, memo, self_types
            )
            body_res = self._transfer_type_stmts(
                stmt.body, rel, current_cls, fscope, iter_active, name_types, memo, iter_esc, self_types
            )
            all_breaks = body_res.breaks
            all_returns = body_res.returns
            all_raises = body_res.raises
            backedges: List[_TypeExitRecord] = list(body_res.continues)
            if body_res.falls:
                backedges.append((body_res.env, body_res.escaped))
            if not backedges:
                break
            nxt_env, nxt_escaped = _merge_type_exits([(cur, cur_escaped), *backedges])
            if nxt_env == cur and nxt_escaped == cur_escaped:
                break
            cur, cur_escaped = nxt_env, nxt_escaped

        out_breaks: List[_TypeExitRecord] = []
        out_continues: List[_TypeExitRecord] = []
        exits: List[_TypeExitRecord] = list(all_breaks)
        if not always_true:
            after_active = dict(active)
            after_active[fscope] = dict(cur)
            after_esc = cur_escaped | self._record_expr_types(
                stmt.test, rel, current_cls, fscope, fscope, after_active, name_types, memo, self_types
            )
            after_env = after_active[fscope]
            if stmt.orelse:
                e_active = dict(active)
                e_active[fscope] = dict(after_env)
                e_res = self._transfer_type_stmts(
                    stmt.orelse, rel, current_cls, fscope, e_active, name_types, memo, after_esc, self_types
                )
                out_breaks.extend(e_res.breaks)
                out_continues.extend(e_res.continues)
                all_returns.extend(e_res.returns)
                all_raises.extend(e_res.raises)
                if e_res.falls:
                    exits.append((e_res.env, e_res.escaped))
            else:
                exits.append((after_env, after_esc))

        if exits:
            out_env, out_escaped = _merge_type_exits(exits)
            return _TypeFlowResult(out_env, True, out_escaped, out_breaks, out_continues, all_returns, all_raises)
        return _TypeFlowResult(cur, False, cur_escaped, out_breaks, out_continues, all_returns, all_raises)

    def _run_type_finally_for_exits(
        self,
        finalbody: Sequence[ast.stmt],
        records: Sequence[_TypeExitRecord],
        rel: str,
        current_cls: Optional[str],
        fscope: _callsites.LexicalScope,
        active: Dict[_callsites.LexicalScope, TypeEnv],
        name_types: Dict[int, FrozenSet[str]],
        memo: _TypeMemo,
        self_types: FrozenSet[str],
    ) -> Tuple[
        List[_TypeExitRecord],
        List[_TypeExitRecord],
        List[_TypeExitRecord],
        List[_TypeExitRecord],
        List[_TypeExitRecord],
    ]:
        if not records:
            return [], [], [], [], []
        in_env, in_escaped = _merge_type_exits(records)
        fin_active = dict(active)
        fin_active[fscope] = dict(in_env)
        fin_res = self._transfer_type_stmts(
            finalbody, rel, current_cls, fscope, fin_active, name_types, memo, in_escaped, self_types
        )
        kept = [(fin_res.env, fin_res.escaped)] if fin_res.falls else []
        return kept, fin_res.breaks, fin_res.continues, fin_res.returns, fin_res.raises

    def _transfer_type_try(
        self,
        stmt: ast.Try,
        rel: str,
        current_cls: Optional[str],
        fscope: _callsites.LexicalScope,
        active: Dict[_callsites.LexicalScope, TypeEnv],
        name_types: Dict[int, FrozenSet[str]],
        memo: _TypeMemo,
        escaped: FrozenSet[str],
        self_types: FrozenSet[str],
    ) -> _TypeFlowResult:
        try_acc = _TypeExcAcc(fscope, dict(active[fscope]), escaped)
        self._type_exc_acc_stack.append(try_acc)
        has_bare_except = any(h.type is None for h in stmt.handlers)
        saved_may_raise: Optional[List[_TypeMayRaiseAcc]] = None
        if has_bare_except and self._type_may_raise_stack:
            saved_may_raise = self._type_may_raise_stack
            self._type_may_raise_stack = [acc for acc in saved_may_raise if acc.fscope is not fscope]
        try:
            b_res = self._transfer_type_stmts(
                stmt.body, rel, current_cls, fscope, active, name_types, memo, escaped, self_types
            )
        finally:
            self._type_exc_acc_stack.pop()
            if saved_may_raise is not None:
                self._type_may_raise_stack = saved_may_raise
        for rec_env, rec_esc in [
            (b_res.env, b_res.escaped),
            *b_res.raises,
            *b_res.returns,
            *b_res.breaks,
            *b_res.continues,
        ]:
            try_acc.merge(rec_env, rec_esc)
        try_exc_env, try_exc_escaped = dict(try_acc.env), try_acc.escaped

        abrupt_acc = _TypeExcAcc(fscope, dict(try_exc_env), try_exc_escaped)

        normal_outcomes: List[_TypeExitRecord] = []
        pending_breaks: List[_TypeExitRecord] = list(b_res.breaks)
        pending_continues: List[_TypeExitRecord] = list(b_res.continues)
        pending_returns: List[_TypeExitRecord] = list(b_res.returns)
        pending_raises: List[_TypeExitRecord] = list(b_res.raises)

        if b_res.falls:
            if stmt.orelse:
                e_active = dict(active)
                e_active[fscope] = dict(b_res.env)
                else_acc = _TypeExcAcc(fscope, dict(b_res.env), b_res.escaped)
                self._type_exc_acc_stack.append(else_acc)
                try:
                    e_res = self._transfer_type_stmts(
                        stmt.orelse, rel, current_cls, fscope, e_active, name_types, memo, b_res.escaped, self_types
                    )
                finally:
                    self._type_exc_acc_stack.pop()
                abrupt_acc.merge(else_acc.env, else_acc.escaped)
                pending_breaks.extend(e_res.breaks)
                pending_continues.extend(e_res.continues)
                pending_returns.extend(e_res.returns)
                pending_raises.extend(e_res.raises)
                if e_res.falls:
                    normal_outcomes.append((e_res.env, e_res.escaped))
            else:
                normal_outcomes.append((b_res.env, b_res.escaped))

        for handler in stmt.handlers:
            h_active = dict(active)
            h_active[fscope] = dict(try_exc_env)
            h_esc = try_exc_escaped
            h_acc = _TypeExcAcc(fscope, dict(try_exc_env), try_exc_escaped)
            self._type_exc_acc_stack.append(h_acc)
            try:
                if handler.type is not None:
                    if _callsites.expr_may_raise(handler.type):
                        self._record_type_may_raise_point(fscope, h_active[fscope], h_esc)
                    h_esc = h_esc | self._record_expr_types(
                        handler.type, rel, current_cls, fscope, fscope, h_active, name_types, memo, self_types
                    )
                if handler.name:
                    h_active[fscope][handler.name] = frozenset()
                h_res = self._transfer_type_stmts(
                    handler.body, rel, current_cls, fscope, h_active, name_types, memo, h_esc, self_types
                )
            finally:
                self._type_exc_acc_stack.pop()
            abrupt_acc.merge(h_acc.env, h_acc.escaped)
            pending_breaks.extend(h_res.breaks)
            pending_continues.extend(h_res.continues)
            pending_returns.extend(h_res.returns)
            pending_raises.extend(h_res.raises)
            if h_res.falls:
                normal_outcomes.append((h_res.env, h_res.escaped))

        abrupt_env, abrupt_escaped = abrupt_acc.env, abrupt_acc.escaped

        if not stmt.finalbody:
            self._record_type_exc_point(fscope, abrupt_env, abrupt_escaped)
            if normal_outcomes:
                out_env, out_escaped = _merge_type_exits(normal_outcomes)
                return _TypeFlowResult(
                    out_env, True, out_escaped, pending_breaks, pending_continues, pending_returns, pending_raises
                )
            return _TypeFlowResult(
                abrupt_env, False, abrupt_escaped, pending_breaks, pending_continues, pending_returns, pending_raises
            )

        out_breaks: List[_TypeExitRecord] = []
        out_continues: List[_TypeExitRecord] = []
        out_returns: List[_TypeExitRecord] = []
        out_raises: List[_TypeExitRecord] = []
        ran_fin_norm: Optional[Tuple[TypeEnv, FrozenSet[str], _TypeFlowResult]] = None

        if normal_outcomes:
            norm_env, norm_escaped = _merge_type_exits(normal_outcomes)
            f_active = dict(active)
            f_active[fscope] = dict(norm_env)
            f_norm = self._transfer_type_stmts(
                stmt.finalbody, rel, current_cls, fscope, f_active, name_types, memo, norm_escaped, self_types
            )
            ran_fin_norm = (norm_env, norm_escaped, f_norm)
            out_env = f_norm.env
            out_escaped = f_norm.escaped
            out_falls = f_norm.falls
            out_breaks.extend(f_norm.breaks)
            out_continues.extend(f_norm.continues)
            out_returns.extend(f_norm.returns)
            out_raises.extend(f_norm.raises)
        else:
            out_env = abrupt_env
            out_escaped = abrupt_escaped
            out_falls = False

        kept_rets, b1, c1, r1, e1 = self._run_type_finally_for_exits(
            stmt.finalbody, pending_returns, rel, current_cls, fscope, active, name_types, memo, self_types
        )
        out_returns.extend(kept_rets)
        out_breaks.extend(b1)
        out_continues.extend(c1)
        out_returns.extend(r1)
        out_raises.extend(e1)

        kept_brks, b2, c2, r2, e2 = self._run_type_finally_for_exits(
            stmt.finalbody, pending_breaks, rel, current_cls, fscope, active, name_types, memo, self_types
        )
        out_breaks.extend(kept_brks)
        out_breaks.extend(b2)
        out_continues.extend(c2)
        out_returns.extend(r2)
        out_raises.extend(e2)

        kept_cnts, b3, c3, r3, e3 = self._run_type_finally_for_exits(
            stmt.finalbody, pending_continues, rel, current_cls, fscope, active, name_types, memo, self_types
        )
        out_continues.extend(kept_cnts)
        out_breaks.extend(b3)
        out_continues.extend(c3)
        out_returns.extend(r3)
        out_raises.extend(e3)

        if ran_fin_norm is not None and ran_fin_norm[0] == abrupt_env and ran_fin_norm[1] == abrupt_escaped:
            f_exc = ran_fin_norm[2]
            if f_exc.falls:
                out_raises.append((f_exc.env, f_exc.escaped))
                self._record_type_exc_point(fscope, f_exc.env, f_exc.escaped)
        else:
            f_exc_active = dict(active)
            f_exc_active[fscope] = dict(abrupt_env)
            f_exc = self._transfer_type_stmts(
                stmt.finalbody, rel, current_cls, fscope, f_exc_active, name_types, memo, abrupt_escaped, self_types
            )
            out_breaks.extend(f_exc.breaks)
            out_continues.extend(f_exc.continues)
            out_returns.extend(f_exc.returns)
            out_raises.extend(f_exc.raises)
            if f_exc.falls:
                out_raises.append((f_exc.env, f_exc.escaped))
                self._record_type_exc_point(fscope, f_exc.env, f_exc.escaped)

        return _TypeFlowResult(out_env, out_falls, out_escaped, out_breaks, out_continues, out_returns, out_raises)

    def _scan_returns_and_self_attrs(self) -> None:
        memo = _TypeMemo(for_propagation=True)
        for qual, info in self.all_funcs.items():
            fnode = info["node"]
            if not isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            rel = info["rel"]
            fscope = self._function_scope(info)
            current_cls = f"{rel}::{info['cls']}" if info["cls"] else None
            is_method = bool(info["cls"] and not info["nested"])
            self_types = self._self_receiver_types(qual, current_cls, is_method, for_propagation=True)
            if isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef)) and fnode.returns is not None:
                ann_scope = fscope.parent or fscope
                rcls = self._resolve_annotation_name(rel, _unwrap_annotation(fnode.returns), ann_scope, def_node=fnode)
                if rcls:
                    self.func_return_class[qual] = rcls
                    continue
            if qual not in self.func_return_class:
                name_types = self._compute_function_types(info, qual, memo)
                sites = self.scoped_sites[qual]
                ret_classes: Set[str] = set()
                if isinstance(fnode, ast.Lambda):
                    ret_classes.update(
                        self._expr_classes(rel, current_cls, fnode.body, name_types, fscope, fscope, self_types)
                    )
                else:
                    for value in info["body"].effective_returns:
                        vscope = sites.node_scopes[id(value)]
                        ret_classes.update(
                            self._expr_classes(rel, current_cls, value, name_types, vscope, fscope, self_types)
                        )
                common = self._common_class(ret_classes)
                if common:
                    self.func_return_class[qual] = common

        for qual, info in self.all_funcs.items():
            if not info["cls"] or info["nested"]:
                continue
            fnode = info["node"]
            if not isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            self_param = self._self_param_name(fnode, True)
            if self_param is None:
                continue
            rel = info["rel"]
            ckey = f"{rel}::{info['cls']}"
            fscope = self._function_scope(info)
            sites = self.scoped_sites[qual]
            self_types = self._self_receiver_types(qual, ckey, True, for_propagation=True)
            name_types = self._compute_function_types(info, qual, memo)
            for sub in info["body"].bindings:
                if isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Attribute):
                    if (
                        isinstance(sub.target.value, ast.Name)
                        and sub.target.value.id == self_param
                        and sites.node_scopes[id(sub.target.value)].binding_scope(self_param) is fscope
                    ):
                        self.instance_attr_names[ckey].add(sub.target.attr)
                        rcls = self._resolve_annotation_name(rel, _unwrap_annotation(sub.annotation), fscope)
                        if not rcls and sub.value is not None:
                            vscope = sites.node_scopes[id(sub.value)]
                            cset = self._expr_classes(rel, ckey, sub.value, name_types, vscope, fscope, self_types)
                            rcls = self._common_class(set(cset))
                        if rcls:
                            self.instance_attr_types[ckey][sub.target.attr] = frozenset((rcls,))
                            self._self_assigned_attr_types[ckey][sub.target.attr] = frozenset((rcls,))
                elif isinstance(sub, ast.Assign) and sub.value is not None:
                    vscope = sites.node_scopes[id(sub.value)]
                    rcls = self._common_class(
                        set(self._expr_classes(rel, ckey, sub.value, name_types, vscope, fscope, self_types))
                    )
                    for tgt in sub.targets:
                        if (
                            isinstance(tgt, ast.Attribute)
                            and isinstance(tgt.value, ast.Name)
                            and tgt.value.id == self_param
                            and sites.node_scopes[id(tgt.value)].binding_scope(self_param) is fscope
                        ):
                            self.instance_attr_names[ckey].add(tgt.attr)
                            if rcls:
                                self.instance_attr_types[ckey].setdefault(tgt.attr, frozenset((rcls,)))
                                self._self_assigned_attr_types[ckey].setdefault(tgt.attr, frozenset((rcls,)))

    def _ordered_param_names(self, fnode: ast.AST, is_method: bool) -> Tuple[List[str], Set[str]]:
        if not isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return [], set()
        posonly = [a.arg for a in fnode.args.posonlyargs]
        regular = [a.arg for a in fnode.args.args]
        pos_args = posonly + regular
        if is_method and not _is_staticmethod(fnode) and pos_args and pos_args[0] in ("self", "cls"):
            if posonly:
                posonly = posonly[1:]
            else:
                regular = regular[1:]
            pos_args = pos_args[1:]
        kw_names = set(regular) | {a.arg for a in fnode.args.kwonlyargs}
        return pos_args, kw_names

    def _dataclass_all_fields(self, ckey: str) -> List[_DataclassField]:
        """按 MRO 基类到派生类顺序合并 ``@dataclass`` 字段（同名覆盖，保留声明顺序）。"""
        mros = self._class_mros(ckey)
        chain = mros[0] if mros else (ckey,)
        ordered: Dict[str, _DataclassField] = {}
        for cls in reversed(chain):
            for dc_field in self._dataclass_fields_raw.get(cls, ()):
                ordered[dc_field.name] = dc_field
        return list(ordered.values())

    def _resolve_dc_factory_type(self, dc_field: _DataclassField) -> Optional[str]:
        if dc_field.factory_type:
            return dc_field.factory_type
        if dc_field.factory_expr is None:
            return None
        atoms = self.binding_index.resolve_expr_atoms(dc_field.rel, dc_field.factory_expr, dc_field.cscope)
        rclasses = {
            self.func_return_class[a.target] for a in atoms if a.kind == "func" and a.target in self.func_return_class
        }
        return self._common_class(rclasses)

    def _resolve_dc_default_types(self, dc_field: _DataclassField) -> FrozenSet[str]:
        if dc_field.factory_expr is not None:
            fac_type = self._resolve_dc_factory_type(dc_field)
            return frozenset((fac_type,)) if fac_type else frozenset()
        if dc_field.default_expr is not None:
            return self._expr_classes(dc_field.rel, None, dc_field.default_expr, {}, dc_field.cscope, dc_field.cscope)
        return frozenset()

    def _defaultdict_factory_expr(
        self,
        rel: str,
        call: ast.Call,
        scope: _callsites.LexicalScope,
    ) -> Optional[ast.expr]:
        """识别 ``collections.defaultdict(default_factory, ...)`` 并返回非 ``None`` 首参工厂表达式。"""
        if not call.args or isinstance(call.args[0], ast.Starred):
            return None
        first = call.args[0]
        if isinstance(first, ast.Constant) and first.value is None:
            return None
        func = _strip_base_expr(call.func)
        atoms = self.binding_index.resolve_expr_atoms(rel, func, scope)
        if any(
            a.kind == "import_attr"
            and (
                (a.target == "collections" and a.attr == "defaultdict")
                or (a.target == "typing" and a.attr == "DefaultDict")
            )
            for a in atoms
        ):
            return first
        return None

    def _extract_static_kw_mapping(
        self,
        expr: ast.expr,
        rel: str,
        current_cls: Optional[str],
        caller_qual: Optional[str],
        name_types: Dict[int, FrozenSet[str]],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str],
        visited: FrozenSet[str] = frozenset(),
    ) -> Tuple[Dict[str, FrozenSet[str]], bool]:
        """展开 ``**{'hook': Other()}`` / ``**dict(hook=Other())`` / 局部静态字典，返回 ``(已确定键->值类型, 是否键集精确)``。"""
        if isinstance(expr, ast.Dict):
            known: Dict[str, FrozenSet[str]] = {}
            is_exact = True
            for k, v in zip(expr.keys, expr.values):
                if k is None:
                    sub_map, sub_exact = self._extract_static_kw_mapping(
                        v, rel, current_cls, caller_qual, name_types, scope, fscope, self_types, visited
                    )
                    if not sub_exact:
                        is_exact = False
                    for sk, sv in sub_map.items():
                        known[sk] = known.get(sk, frozenset()) | sv
                elif isinstance(k, ast.Constant) and isinstance(k.value, str):
                    cset = self._expr_classes(rel, current_cls, v, name_types, scope, fscope, self_types)
                    known[k.value] = known.get(k.value, frozenset()) | cset
                else:
                    is_exact = False
            return known, is_exact
        if isinstance(expr, ast.IfExp):
            l_map, l_exact = self._extract_static_kw_mapping(
                expr.body, rel, current_cls, caller_qual, name_types, scope, fscope, self_types, visited
            )
            r_map, r_exact = self._extract_static_kw_mapping(
                expr.orelse, rel, current_cls, caller_qual, name_types, scope, fscope, self_types, visited
            )
            if not (l_exact and r_exact):
                return {}, False
            inter = set(l_map) & set(r_map)
            merged = {k: l_map[k] | r_map[k] for k in inter}
            return merged, (set(l_map) == set(r_map))
        if isinstance(expr, ast.Call):
            if _callsites.is_unshadowed_builtin(expr.func, scope, frozenset(("dict",))) is None:
                return {}, False
            if len(expr.args) > 1 or any(isinstance(a, ast.Starred) for a in expr.args):
                return {}, False
            known = {}
            is_exact = True
            if expr.args:
                sub_map, sub_exact = self._extract_static_kw_mapping(
                    expr.args[0], rel, current_cls, caller_qual, name_types, scope, fscope, self_types, visited
                )
                if not sub_exact:
                    is_exact = False
                known.update(sub_map)
            for kw in expr.keywords:
                if kw.arg is None:
                    sub_map, sub_exact = self._extract_static_kw_mapping(
                        kw.value, rel, current_cls, caller_qual, name_types, scope, fscope, self_types, visited
                    )
                    if not sub_exact:
                        is_exact = False
                    for sk, sv in sub_map.items():
                        known[sk] = known.get(sk, frozenset()) | sv
                else:
                    cset = self._expr_classes(rel, current_cls, kw.value, name_types, scope, fscope, self_types)
                    known[kw.arg] = known.get(kw.arg, frozenset()) | cset
            return known, is_exact
        if isinstance(expr, ast.Name) and caller_qual and caller_qual in self.all_funcs:
            if expr.id in visited or scope.binding_scope(expr.id) is not fscope:
                return {}, False
            fnode = self.all_funcs[caller_qual]["node"]
            if not isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return {}, False
            param_names = {a.arg for a in [*fnode.args.posonlyargs, *fnode.args.args, *fnode.args.kwonlyargs]}
            if fnode.args.vararg:
                param_names.add(fnode.args.vararg.arg)
            if fnode.args.kwarg:
                param_names.add(fnode.args.kwarg.arg)
            if expr.id in param_names:
                return {}, False
            rhs_exprs: List[ast.expr] = []
            tc_ifs = self.parsed_by_rel[rel].tc_ifs
            for node in _callsites.walk_runtime_body(fnode, tc_ifs):
                if isinstance(node, ast.Assign):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name) and tgt.id == expr.id:
                            rhs_exprs.append(node.value)
                        elif (
                            isinstance(tgt, ast.Subscript)
                            and isinstance(tgt.value, ast.Name)
                            and tgt.value.id == expr.id
                        ):
                            return {}, False
                        elif expr.id in _extract_target_names(tgt):
                            return {}, False
                elif isinstance(node, ast.AnnAssign):
                    if isinstance(node.target, ast.Name) and node.target.id == expr.id:
                        if node.value is None:
                            return {}, False
                        rhs_exprs.append(node.value)
                    elif (
                        isinstance(node.target, ast.Subscript)
                        and isinstance(node.target.value, ast.Name)
                        and node.target.value.id == expr.id
                    ):
                        return {}, False
                elif isinstance(node, ast.AugAssign):
                    if expr.id in _extract_target_names(node.target):
                        return {}, False
                elif isinstance(node, ast.Delete):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name) and tgt.id == expr.id:
                            return {}, False
                        if (
                            isinstance(tgt, ast.Subscript)
                            and isinstance(tgt.value, ast.Name)
                            and tgt.value.id == expr.id
                        ):
                            return {}, False
                elif isinstance(node, (ast.For, ast.AsyncFor)):
                    if expr.id in _extract_target_names(node.target):
                        return {}, False
                elif isinstance(node, (ast.With, ast.AsyncWith)):
                    for item in node.items:
                        if item.optional_vars is not None and expr.id in _extract_target_names(item.optional_vars):
                            return {}, False
                elif isinstance(node, ast.ExceptHandler) and node.name == expr.id:
                    return {}, False
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == expr.id
                    and node.func.attr in ("pop", "popitem", "clear", "update", "setdefault")
                ):
                    return {}, False
            if not rhs_exprs:
                return {}, False
            sub_maps: List[Dict[str, FrozenSet[str]]] = []
            for rhs in rhs_exprs:
                s_map, s_exact = self._extract_static_kw_mapping(
                    rhs, rel, current_cls, caller_qual, name_types, scope, fscope, self_types, visited | {expr.id}
                )
                if not s_exact:
                    return {}, False
                sub_maps.append(s_map)
            inter = set(sub_maps[0])
            union = set(sub_maps[0])
            for sm in sub_maps[1:]:
                inter &= set(sm)
                union |= set(sm)
            merged = {k: frozenset().union(*(sm[k] for sm in sub_maps)) for k in inter}
            return merged, (inter == union)
        return {}, False

    def _direct_constructed_dataclasses(
        self,
        rel: str,
        func: ast.expr,
        scope: _callsites.LexicalScope,
        name_types: Dict[int, FrozenSet[str]],
    ) -> List[str]:
        """返回由该调用直接构造且使用合成 ``__init__`` 的第一方 ``@dataclass`` 类列表。"""
        candidates: Set[str] = set()
        if isinstance(func, ast.Subscript):
            candidates.update(self._resolve_subscript_constructor_classes(rel, func, scope))
        elif isinstance(func, ast.Name):
            atoms = self.binding_index.resolve_name_node(rel, func, scope)
            candidates.update(a.target for a in atoms if a.kind == "class")
            if not candidates and func.id == "cls":
                candidates.update(name_types.get(id(func), frozenset()))
        elif isinstance(func, ast.Attribute):
            atoms = self.binding_index.resolve_expr_atoms(rel, func, scope)
            candidates.update(a.target for a in atoms if a.kind == "class")
        elif isinstance(func, ast.IfExp):
            candidates.update(self._direct_constructed_dataclasses(rel, func.body, scope, name_types))
            candidates.update(self._direct_constructed_dataclasses(rel, func.orelse, scope, name_types))
        return sorted(cls for cls in candidates if cls in self._dataclass_classes)

    def _record_dataclass_construction(
        self,
        cls: str,
        rel: str,
        current_cls: Optional[str],
        caller_qual: Optional[str],
        sub: ast.Call,
        name_types: Dict[int, FrozenSet[str]],
        cscope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str],
        acc: _PropagationAcc,
    ) -> None:
        acc.constructed_dataclasses.add(cls)
        all_fields = self._dataclass_all_fields(cls)
        if not all_fields:
            return
        init_fields = [f for f in all_fields if f.init]
        init_by_name = {f.name: f for f in init_fields}
        supplied: Set[str] = set()
        has_unknown_star = any(isinstance(arg, ast.Starred) for arg in sub.args)
        has_unknown_kwstar = False
        for idx, arg_expr in enumerate(sub.args):
            if isinstance(arg_expr, ast.Starred):
                break
            if idx >= len(init_fields):
                break
            dc_field = init_fields[idx]
            supplied.add(dc_field.name)
            if not dc_field.is_init_var:
                cset = self._expr_classes(rel, current_cls, arg_expr, name_types, cscope, fscope, self_types)
                if cset:
                    acc.dc_field_types[cls][dc_field.name].update(cset)
                else:
                    acc.dc_unknown_fields[cls].add(dc_field.name)
        for kw in sub.keywords:
            if kw.arg is not None:
                if kw.arg in init_by_name:
                    dc_field = init_by_name[kw.arg]
                    supplied.add(dc_field.name)
                    if not dc_field.is_init_var:
                        cset = self._expr_classes(rel, current_cls, kw.value, name_types, cscope, fscope, self_types)
                        if cset:
                            acc.dc_field_types[cls][dc_field.name].update(cset)
                        else:
                            acc.dc_unknown_fields[cls].add(dc_field.name)
            else:
                kw_map, kw_exact = self._extract_static_kw_mapping(
                    kw.value, rel, current_cls, caller_qual, name_types, cscope, fscope, self_types
                )
                if not kw_exact:
                    has_unknown_kwstar = True
                for kname, cset in kw_map.items():
                    if kname in init_by_name:
                        dc_field = init_by_name[kname]
                        supplied.add(dc_field.name)
                        if not dc_field.is_init_var:
                            if cset:
                                acc.dc_field_types[cls][dc_field.name].update(cset)
                            else:
                                acc.dc_unknown_fields[cls].add(dc_field.name)
        for dc_field in all_fields:
            if dc_field.is_init_var:
                continue
            if dc_field.name not in supplied:
                if dc_field.factory_expr is not None or dc_field.default_expr is not None:
                    acc.omitted_dc_defaults[cls].add(dc_field.name)
                if has_unknown_star or has_unknown_kwstar:
                    acc.dc_unknown_fields[cls].add(dc_field.name)

    def _reconcile_dataclass_field_types(self, acc: _PropagationAcc) -> bool:
        """按本轮观测到的构造调用缺省情况精确同步 ``@dataclass`` 实例属性类型。"""
        changed = False
        for cls in self._dataclass_classes:
            all_fields = self._dataclass_all_fields(cls)
            if not all_fields:
                continue
            is_constructed = cls in acc.constructed_dataclasses
            omitted = acc.omitted_dc_defaults.get(cls, set())
            supplied_map = acc.dc_field_types.get(cls, {})
            unknown_fields = acc.dc_unknown_fields.get(cls, set())
            for dc_field in all_fields:
                if dc_field.is_init_var:
                    continue
                fname = dc_field.name
                default_types = self._resolve_dc_default_types(dc_field)
                self_types_assigned = self._self_assigned_attr_types.get(cls, {}).get(fname, frozenset())
                new_types: Set[str] = set(self_types_assigned)
                if not is_constructed:
                    if default_types:
                        new_types.update(default_types)
                    elif dc_field.ann_type:
                        new_types.add(dc_field.ann_type)
                else:
                    new_types.update(supplied_map.get(fname, ()))
                    if fname in omitted and default_types:
                        new_types.update(default_types)
                    if fname in unknown_fields and dc_field.ann_type:
                        new_types.add(dc_field.ann_type)
                    if not new_types and dc_field.ann_type and dc_field.factory_expr is None and not default_types:
                        new_types.add(dc_field.ann_type)
                frozen_new = frozenset(new_types)
                prev = self.instance_attr_types[cls].get(fname, frozenset())
                if frozen_new != prev:
                    if frozen_new:
                        self.instance_attr_types[cls][fname] = frozen_new
                    else:
                        self.instance_attr_types[cls].pop(fname, None)
                    changed = True
        return changed

    def _resolve_subscript_constructor_classes(
        self,
        rel: str,
        func: ast.Subscript,
        scope: _callsites.LexicalScope,
    ) -> FrozenSet[str]:
        """剥离泛型下标 ``Box[int]`` / ``mod.Box[int]``，仅当基底解析为类或已知内置构造器时返回类集合。"""
        base = _strip_base_expr(func)
        if isinstance(base, ast.Name):
            owner = scope.binding_scope(base.id)
            atoms = self.binding_index.resolve_name_node(rel, base, scope) if owner is not None else frozenset()
            if (owner is None or (owner.kind == _callsites.SCOPE_CLASS and not atoms)) and (
                base.id in BUILTIN_CONSTRUCTORS or base.id in BUILTIN_ANNOTATIONS
            ):
                return frozenset((BUILTIN_TYPE_TAG,))
            out: Set[str] = set()
            for atom in atoms:
                if atom.kind == "class" and atom.target in self.all_classes:
                    out.add(atom.target)
                elif self._is_external(atom):
                    out.add(BUILTIN_TYPE_TAG)
            return frozenset(out)
        if isinstance(base, ast.Attribute):
            atoms = self.binding_index.resolve_expr_atoms(rel, base, scope)
            out = set()
            for atom in atoms:
                if atom.kind == "class" and atom.target in self.all_classes:
                    out.add(atom.target)
                elif self._is_external(atom):
                    out.add(BUILTIN_TYPE_TAG)
            return frozenset(out)
        return frozenset()

    def _split_receiver_classes(
        self,
        rel: str,
        current_cls: Optional[str],
        recv_expr: ast.expr,
        name_types: Dict[int, FrozenSet[str]],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str],
    ) -> Tuple[FrozenSet[str], FrozenSet[str], bool]:
        """区分属性访问基底中的类对象接收者、实例接收者与内置/未知标记 ``(class_obj_classes, instance_classes, has_builtin)``。"""
        if isinstance(recv_expr, ast.Name):
            if recv_expr.id == "cls" and fscope in self._classmethod_scopes and scope.binding_scope("cls") is fscope:
                local_t = name_types.get(id(recv_expr), frozenset())
                fp = frozenset(c for c in local_t if not _is_builtin_like(c))
                if fp:
                    return fp, frozenset(), any(_is_builtin_like(c) for c in local_t)
            owner = scope.binding_scope(recv_expr.id)
            if owner is not None:
                atoms = self.binding_index.resolve_name_node(rel, recv_expr, scope)
                cls_atoms = frozenset(a.target for a in atoms if a.kind == "class" and a.target in self.all_classes)
                if cls_atoms:
                    if all(a.kind == "class" for a in atoms):
                        return cls_atoms, frozenset(), False
                    raw = self._expr_classes(rel, current_cls, recv_expr, name_types, scope, fscope, self_types)
                    all_c = frozenset(c for c in raw if not _is_builtin_like(c))
                    return cls_atoms, all_c, any(_is_builtin_like(c) for c in raw)
        elif isinstance(recv_expr, ast.Attribute):
            if recv_expr.attr == "__class__":
                raw = self._expr_classes(rel, current_cls, recv_expr.value, name_types, scope, fscope, self_types)
                cset = frozenset(c for c in raw if not _is_builtin_like(c))
                return cset, frozenset(), any(_is_builtin_like(c) for c in raw)
            atoms = self.binding_index.resolve_expr_atoms(rel, recv_expr, scope)
            cls_atoms = frozenset(a.target for a in atoms if a.kind == "class" and a.target in self.all_classes)
            if cls_atoms and all(a.kind == "class" for a in atoms):
                return cls_atoms, frozenset(), False
        elif isinstance(recv_expr, ast.IfExp):
            lc, li, lb = self._split_receiver_classes(
                rel, current_cls, recv_expr.body, name_types, scope, fscope, self_types
            )
            rc, ri, rb = self._split_receiver_classes(
                rel, current_cls, recv_expr.orelse, name_types, scope, fscope, self_types
            )
            return lc | rc, li | ri, lb or rb
        elif isinstance(recv_expr, ast.Subscript):
            generic_cls = self._resolve_subscript_constructor_classes(rel, recv_expr, scope)
            fp = frozenset(c for c in generic_cls if not _is_builtin_like(c))
            if fp:
                return fp, frozenset(), any(_is_builtin_like(c) for c in generic_cls)
        raw = self._expr_classes(rel, current_cls, recv_expr, name_types, scope, fscope, self_types)
        all_c = frozenset(c for c in raw if not _is_builtin_like(c))
        return frozenset(), all_c, any(_is_builtin_like(c) for c in raw)

    def _unbound_self_arg_expr(self, call_node: ast.Call, target_fnode: Optional[ast.AST]) -> Optional[ast.expr]:
        """提取未绑定类方法调用 ``Y.go(self, x)`` 的真实接收者实参表达式（星号展开返回 None）。"""
        if call_node.args:
            first = call_node.args[0]
            return None if isinstance(first, ast.Starred) else first
        if isinstance(target_fnode, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            if not target_fnode.args.posonlyargs and target_fnode.args.args:
                self_name = target_fnode.args.args[0].arg
                for kw in call_node.keywords:
                    if kw.arg == self_name:
                        return kw.value
        return None

    def _unbound_receiver_classes(
        self,
        rel: str,
        current_cls: Optional[str],
        call_node: ast.Call,
        target_fnode: Optional[ast.AST],
        name_types: Dict[int, FrozenSet[str]],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str],
    ) -> FrozenSet[str]:
        arg_expr = self._unbound_self_arg_expr(call_node, target_fnode)
        if arg_expr is None:
            return frozenset()
        cset = self._expr_classes(rel, current_cls, arg_expr, name_types, scope, fscope, self_types)
        return frozenset(c for c in cset if not _is_builtin_like(c))

    def _callable_attr_targets(
        self,
        rcls: str,
        attr: str,
        *,
        is_class_obj: bool = False,
    ) -> List[Tuple[str, FrozenSet[str], bool]]:
        """当类/实例属性本身是实现 ``__call__`` 的仓内实例时，返回其 ``__call__`` 目标列表。"""
        out: List[Tuple[str, FrozenSet[str], bool]] = []
        for acls in sorted(self._lookup_attr_types(rcls, attr, is_class_obj=is_class_obj)):
            if _is_builtin_like(acls):
                continue
            for cm in self.lookup_members(acls, "__call__"):
                if cm.kind == "bound_classmethod" and cm.qual:
                    rset = frozenset((cm.bound_cls,)) if cm.bound_cls else frozenset()
                    out.append((cm.qual, rset, True))
                elif cm.kind == "method" and cm.qual:
                    tinfo = self.all_funcs.get(cm.qual)
                    tfnode = tinfo["node"] if tinfo is not None else None
                    rset = frozenset() if (tfnode is not None and _is_staticmethod(tfnode)) else frozenset((acls,))
                    out.append((cm.qual, rset, False))
        return out

    def _resolve_call_targets_for_func(
        self,
        rel: str,
        current_cls: Optional[str],
        func: ast.expr,
        call_node: ast.Call,
        name_types: Dict[int, FrozenSet[str]],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str],
    ) -> List[Tuple[str, FrozenSet[str], int, bool]]:
        if isinstance(func, ast.IfExp):
            left = self._resolve_call_targets_for_func(
                rel, current_cls, func.body, call_node, name_types, scope, fscope, self_types
            )
            right = self._resolve_call_targets_for_func(
                rel, current_cls, func.orelse, call_node, name_types, scope, fscope, self_types
            )
            return list(dict.fromkeys((*left, *right)))
        if isinstance(func, ast.Lambda):
            lqual = self.node_to_qual.get(id(func))
            return [(lqual, frozenset(), 0, False)] if lqual else []
        if isinstance(func, ast.Subscript):
            cset = self._resolve_subscript_constructor_classes(rel, func, scope)
            out: List[Tuple[str, FrozenSet[str], int, bool]] = []
            for cls in sorted(c for c in cset if not _is_builtin_like(c)):
                for member in self.lookup_members(cls, "__init__"):
                    if member.kind == "method" and member.qual:
                        out.append((member.qual, frozenset((cls,)), 0, False))
            return out
        if isinstance(func, ast.Name):
            atoms = self.binding_index.resolve_name_node(rel, func, scope)
            out = []
            for atom in atoms:
                if atom.kind == "func":
                    out.append((atom.target, frozenset(), 0, False))
                elif atom.kind == "class" and atom.target in self.all_classes:
                    for member in self.lookup_members(atom.target, "__init__"):
                        if member.kind == "method" and member.qual:
                            out.append((member.qual, frozenset((atom.target,)), 0, False))
            return out
        if isinstance(func, ast.Attribute):
            if self._is_unshadowed_super_call(func.value, scope):
                assert isinstance(func.value, ast.Call)
                pairs, _has_unknown = self._resolve_super_pairs(
                    rel, current_cls, func.value, name_types, scope, fscope, self_types
                )
                out = []
                for rcls, acls in pairs:
                    for member in self.lookup_members(rcls, func.attr, start_after=acls):
                        if member.kind == "bound_classmethod" and member.qual:
                            rset = frozenset((member.bound_cls,)) if member.bound_cls else frozenset()
                            out.append((member.qual, rset, 0, True))
                        elif member.kind == "method" and member.qual:
                            tinfo = self.all_funcs.get(member.qual)
                            tfnode = tinfo["node"] if tinfo is not None else None
                            rset = (
                                frozenset() if (tfnode is not None and _is_staticmethod(tfnode)) else frozenset((rcls,))
                            )
                            out.append((member.qual, rset, 0, False))
                return out
            mod_atoms = self.binding_index.resolve_expr_atoms(rel, func, scope)
            if mod_atoms:
                out = []
                for atom in mod_atoms:
                    if atom.kind == "func":
                        out.append((atom.target, frozenset(), 0, False))
                    elif atom.kind == "class" and atom.target in self.all_classes:
                        for member in self.lookup_members(atom.target, "__init__"):
                            if member.kind == "method" and member.qual:
                                out.append((member.qual, frozenset((atom.target,)), 0, False))
                if out:
                    return out
            cls_objs, instances, _has_builtin = self._split_receiver_classes(
                rel, current_cls, func.value, name_types, scope, fscope, self_types
            )
            out = []
            for cls in sorted(cls_objs):
                members = self.lookup_members(cls, func.attr)
                saw_attr = False
                for member in members:
                    if member.kind == "bound_classmethod" and member.qual:
                        rset = frozenset((member.bound_cls,)) if member.bound_cls else frozenset()
                        out.append((member.qual, rset, 0, True))
                    elif member.kind == "method" and member.qual:
                        tinfo = self.all_funcs.get(member.qual)
                        tfnode = tinfo["node"] if tinfo is not None else None
                        if tfnode is not None and _is_staticmethod(tfnode):
                            out.append((member.qual, frozenset(), 0, False))
                        elif tfnode is not None and _is_classmethod(tfnode):
                            out.append((member.qual, frozenset((cls,)), 0, False))
                        else:
                            real_recv = self._unbound_receiver_classes(
                                rel, current_cls, call_node, tfnode, name_types, scope, fscope, self_types
                            )
                            out.append((member.qual, real_recv, 1, False))
                    elif member.kind == "attr":
                        saw_attr = True
                if saw_attr:
                    for cqual, crset, cfixed in self._callable_attr_targets(cls, func.attr, is_class_obj=True):
                        out.append((cqual, crset, 0, cfixed))
            for rcls in sorted(instances):
                members = self.lookup_members(rcls, func.attr)
                saw_attr = False
                for member in members:
                    if member.kind == "bound_classmethod" and member.qual:
                        rset = frozenset((member.bound_cls,)) if member.bound_cls else frozenset()
                        out.append((member.qual, rset, 0, True))
                    elif member.kind == "method" and member.qual:
                        tinfo = self.all_funcs.get(member.qual)
                        tfnode = tinfo["node"] if tinfo is not None else None
                        rset = frozenset() if (tfnode is not None and _is_staticmethod(tfnode)) else frozenset((rcls,))
                        out.append((member.qual, rset, 0, False))
                    elif member.kind == "attr":
                        saw_attr = True
                if saw_attr or (not members and self._has_instance_attr(rcls, func.attr)):
                    for cqual, crset, cfixed in self._callable_attr_targets(rcls, func.attr, is_class_obj=False):
                        out.append((cqual, crset, 0, cfixed))
            return out
        return []

    def _resolve_call_targets(
        self,
        rel: str,
        current_cls: Optional[str],
        call_node: ast.Call,
        name_types: Dict[int, FrozenSet[str]],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str] = frozenset(),
    ) -> List[Tuple[str, FrozenSet[str], int, bool]]:
        """返回命中目标列表 ``[(target_qual, receiver_classes, consumed_positional, fixed_receiver)]``。"""
        return self._resolve_call_targets_for_func(
            rel, current_cls, call_node.func, call_node, name_types, scope, fscope, self_types
        )

    def _is_unobserved_self_dispatch(
        self,
        caller_qual: Optional[str],
        self_param: Optional[str],
        call_node: ast.Call,
        target_fnode: Optional[ast.AST],
        consumed_positional: int,
        cscope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
    ) -> bool:
        """若当前方法尚未被观测到真实接收者，跳过把猜想的 self 接收者向下游传播。"""
        if caller_qual is None or self_param is None or caller_qual in self.inferred_receiver_classes:
            return False
        if consumed_positional == 1:
            arg_expr = self._unbound_self_arg_expr(call_node, target_fnode)
            return (
                arg_expr is not None
                and isinstance(arg_expr, ast.Name)
                and arg_expr.id == self_param
                and cscope.binding_scope(self_param) is fscope
            )
        if not isinstance(call_node.func, ast.Attribute):
            return False
        recv = call_node.func.value
        if isinstance(recv, ast.Name) and recv.id == self_param and cscope.binding_scope(self_param) is fscope:
            return True
        if self._is_unshadowed_super_call(recv, cscope):
            assert isinstance(recv, ast.Call)
            if not recv.args:
                return True
            if (
                len(recv.args) == 2
                and isinstance(recv.args[1], ast.Name)
                and recv.args[1].id == self_param
                and cscope.binding_scope(self_param) is fscope
            ):
                return True
        return False

    def _collect_call_propagation(
        self,
        rel: str,
        current_cls: Optional[str],
        caller_qual: Optional[str],
        self_param: Optional[str],
        sub: ast.Call,
        name_types: Dict[int, FrozenSet[str]],
        cscope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str],
        acc: _PropagationAcc,
    ) -> None:
        for dc_cls in self._direct_constructed_dataclasses(rel, sub.func, cscope, name_types):
            self._record_dataclass_construction(
                dc_cls, rel, current_cls, caller_qual, sub, name_types, cscope, fscope, self_types, acc
            )
        factory_expr = self._defaultdict_factory_expr(rel, sub, cscope)
        if factory_expr is not None:
            empty_call = ast.Call(func=factory_expr, args=[], keywords=[])
            for dc_cls in self._direct_constructed_dataclasses(rel, factory_expr, cscope, name_types):
                self._record_dataclass_construction(
                    dc_cls, rel, current_cls, caller_qual, empty_call, name_types, cscope, fscope, self_types, acc
                )
            for target_qual, recv_classes, _consumed, fixed_recv in self._resolve_call_targets_for_func(
                rel, current_cls, factory_expr, empty_call, name_types, cscope, fscope, self_types
            ):
                if target_qual in self.all_funcs and recv_classes:
                    skip_recv = (not fixed_recv) and self._is_unobserved_self_dispatch(
                        caller_qual, self_param, empty_call, self.all_funcs[target_qual]["node"], 0, cscope, fscope
                    )
                    if not skip_recv:
                        acc.receivers[target_qual].update(recv_classes)
        targets = self._resolve_call_targets(rel, current_cls, sub, name_types, cscope, fscope, self_types)
        if not targets:
            return
        for target_qual, recv_classes, consumed_positional, fixed_recv in targets:
            if target_qual not in self.all_funcs:
                continue
            tinfo = self.all_funcs[target_qual]
            skip_recv = (not fixed_recv) and self._is_unobserved_self_dispatch(
                caller_qual, self_param, sub, tinfo["node"], consumed_positional, cscope, fscope
            )
            if recv_classes and not skip_recv:
                acc.receivers[target_qual].update(recv_classes)
            if len(targets) != 1:
                continue
            is_method_like = bool(consumed_positional or recv_classes or (tinfo["cls"] and not tinfo["nested"]))
            pos_params, kw_param_names = self._ordered_param_names(tinfo["node"], is_method_like)
            if not (consumed_positional and sub.args and isinstance(sub.args[0], ast.Starred)):
                for idx, arg_expr in enumerate(sub.args[consumed_positional:]):
                    if idx >= len(pos_params) or isinstance(arg_expr, ast.Starred):
                        break
                    for acls in self._expr_classes(rel, current_cls, arg_expr, name_types, cscope, fscope, self_types):
                        if acls != BUILTIN_TYPE_TAG:
                            acc.params[target_qual][pos_params[idx]].add(acls)
            for kw in sub.keywords:
                if kw.arg and kw.arg in kw_param_names:
                    for acls in self._expr_classes(rel, current_cls, kw.value, name_types, cscope, fscope, self_types):
                        if acls != BUILTIN_TYPE_TAG:
                            acc.params[target_qual][kw.arg].add(acls)

    def _propagate_module_top_level_calls(
        self,
        memo: _TypeMemo,
        acc: _PropagationAcc,
    ) -> None:
        for rel, parsed in self.parsed_by_rel.items():
            mod_scope = self.binding_index.module_scopes[rel][id(parsed.tree)]
            mod_name_types: Dict[int, FrozenSet[str]] = {}
            mod_res = self._transfer_type_stmts(
                parsed.tree.body, rel, None, mod_scope, {mod_scope: {}}, mod_name_types, memo, frozenset()
            )
            mod_name = _callsites.module_name_from_rel(rel)
            dd_map = {
                var: frozenset(t for t in tset if t.startswith(_DEFAULTDICT_PREFIX))
                for var, tset in mod_res.env.items()
                if any(t.startswith(_DEFAULTDICT_PREFIX) for t in tset)
            }
            if dd_map:
                self._module_defaultdict_types[mod_name] = dd_map
            sites = _callsites.collect_scoped_sites(parsed.tree, self.binding_index.module_scopes[rel], parsed.tc_ifs)
            body = _callsites.RuntimeBody(parsed.tree, parsed.tc_ifs)
            for sub in body.calls:
                cscope = sites.node_scopes[id(sub)]
                self._collect_call_propagation(
                    rel,
                    None,
                    None,
                    None,
                    sub,
                    mod_name_types,
                    cscope,
                    mod_scope,
                    frozenset(),
                    acc,
                )

    def _propagate_interprocedural_types(self) -> None:
        """多轮不动点跨函数调用点实参类型、方法真实接收者集合与 ``@dataclass`` 字段类型传播。"""
        for _round in range(4):
            memo = _TypeMemo(for_propagation=True)
            acc = _PropagationAcc()
            self._propagate_module_top_level_calls(memo, acc)
            for qual, info in self.all_funcs.items():
                rel = info["rel"]
                current_cls = f"{rel}::{info['cls']}" if info["cls"] else None
                is_method = bool(info["cls"] and not info["nested"])
                self_param = self._self_param_name(info["node"], is_method)
                self_types = self._self_receiver_types(qual, current_cls, is_method, for_propagation=True)
                fscope = self._function_scope(info)
                sites = self.scoped_sites[qual]
                name_types = self._compute_function_types(info, qual, memo)
                for sub in info["body"].calls:
                    cscope = sites.node_scopes[id(sub)]
                    self._collect_call_propagation(
                        rel,
                        current_cls,
                        qual,
                        self_param,
                        sub,
                        name_types,
                        cscope,
                        fscope,
                        self_types,
                        acc,
                    )
            changed = self._reconcile_dataclass_field_types(acc)
            for tqual, pmap in acc.params.items():
                for pname, cset in pmap.items():
                    common = self._common_class(cset)
                    if common and common != BUILTIN_TYPE_TAG:
                        if self.inferred_param_types[tqual].get(pname) != common:
                            self.inferred_param_types[tqual][pname] = common
                            changed = True
            for tqual, rset in acc.receivers.items():
                prev = self.inferred_receiver_classes.get(tqual)
                if prev is None or not rset.issubset(prev):
                    self.inferred_receiver_classes[tqual].update(rset)
                    changed = True
            if not changed:
                break
            self._scan_returns_and_self_attrs()
        self._final_type_memo = None

    def _call_func_classes(
        self,
        rel: str,
        current_cls: Optional[str],
        func: ast.expr,
        name_types: Dict[int, FrozenSet[str]],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str],
    ) -> FrozenSet[str]:
        out: Set[str] = set()
        if isinstance(func, ast.IfExp):
            return self._call_func_classes(
                rel, current_cls, func.body, name_types, scope, fscope, self_types
            ) | self._call_func_classes(rel, current_cls, func.orelse, name_types, scope, fscope, self_types)
        if isinstance(func, ast.Lambda):
            lqual = self.node_to_qual.get(id(func))
            if lqual and lqual in self.func_return_class:
                return frozenset((self.func_return_class[lqual],))
            return frozenset()
        if isinstance(func, ast.Subscript):
            return self._resolve_subscript_constructor_classes(rel, func, scope)
        if isinstance(func, ast.Name):
            owner = scope.binding_scope(func.id)
            atoms = self.binding_index.resolve_name_node(rel, func, scope) if owner is not None else frozenset()
            if owner is None or (owner.kind == _callsites.SCOPE_CLASS and not atoms):
                return frozenset((BUILTIN_TYPE_TAG,)) if func.id in BUILTIN_CONSTRUCTORS else frozenset()
            for atom in atoms:
                if atom.kind == "class" and atom.target in self.all_classes:
                    out.add(atom.target)
                elif atom.kind == "func" and atom.target in self.func_return_class:
                    out.add(self.func_return_class[atom.target])
                elif self._is_external(atom):
                    out.add(BUILTIN_TYPE_TAG)
            if not out:
                local_t = name_types.get(id(func))
                if func.id == "cls" and local_t:
                    out.update(local_t)
                elif local_t and all(_is_builtin_like(c) for c in local_t):
                    out.add(BUILTIN_TYPE_TAG)
            return frozenset(out)
        if isinstance(func, ast.Attribute):
            if func.attr == "__class__":
                return self._expr_classes(rel, current_cls, func.value, name_types, scope, fscope, self_types)
            if self._is_unshadowed_super_call(func.value, scope):
                assert isinstance(func.value, ast.Call)
                pairs, _ = self._resolve_super_pairs(
                    rel, current_cls, func.value, name_types, scope, fscope, self_types
                )
                for rcls, acls in pairs:
                    for member in self.lookup_members(rcls, func.attr, start_after=acls):
                        if member.kind in ("method", "bound_classmethod") and member.qual in self.func_return_class:
                            out.add(self.func_return_class[member.qual])
                return frozenset(out)
            mod_atoms = self.binding_index.resolve_expr_atoms(rel, func, scope)
            for atom in mod_atoms:
                if atom.kind == "class" and atom.target in self.all_classes:
                    out.add(atom.target)
                elif atom.kind == "func" and atom.target in self.func_return_class:
                    out.add(self.func_return_class[atom.target])
                elif self._is_external(atom):
                    out.add(BUILTIN_TYPE_TAG)
            if out:
                return frozenset(out)
            cls_objs, instances, has_builtin = self._split_receiver_classes(
                rel, current_cls, func.value, name_types, scope, fscope, self_types
            )
            if has_builtin:
                out.add(BUILTIN_TYPE_TAG)
            for is_cls_obj, pool in ((True, cls_objs), (False, instances)):
                for rcls in pool:
                    members = self.lookup_members(rcls, func.attr)
                    saw_attr = False
                    for member in members:
                        if member.kind in ("method", "bound_classmethod") and member.qual in self.func_return_class:
                            out.add(self.func_return_class[member.qual])
                        elif member.kind == "attr":
                            saw_attr = True
                    if saw_attr or (not is_cls_obj and not members and self._has_instance_attr(rcls, func.attr)):
                        for cqual, _crset, _cfixed in self._callable_attr_targets(
                            rcls, func.attr, is_class_obj=is_cls_obj
                        ):
                            if cqual in self.func_return_class:
                                out.add(self.func_return_class[cqual])
            return frozenset(out)
        return frozenset()

    def _call_expr_classes(
        self,
        rel: str,
        current_cls: Optional[str],
        expr: ast.Call,
        name_types: Dict[int, FrozenSet[str]],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str] = frozenset(),
    ) -> FrozenSet[str]:
        factory_expr = self._defaultdict_factory_expr(rel, expr, scope)
        if factory_expr is not None:
            elem_classes = self._call_func_classes(
                rel, current_cls, factory_expr, name_types, scope, fscope, self_types
            )
            tags = {_make_defaultdict_tag(c) if not _is_builtin_like(c) else BUILTIN_TYPE_TAG for c in elem_classes}
            return frozenset(tags) if tags else frozenset((BUILTIN_TYPE_TAG,))
        return self._call_func_classes(rel, current_cls, expr.func, name_types, scope, fscope, self_types)

    def _expr_classes(
        self,
        rel: str,
        current_cls: Optional[str],
        expr: ast.AST,
        name_types: Dict[int, FrozenSet[str]],
        scope: _callsites.LexicalScope,
        fscope: _callsites.LexicalScope,
        self_types: FrozenSet[str] = frozenset(),
    ) -> FrozenSet[str]:
        if isinstance(expr, (ast.List, ast.Dict, ast.Set, ast.Tuple, ast.ListComp, ast.DictComp, ast.SetComp)):
            return frozenset((BUILTIN_TYPE_TAG,))
        if isinstance(expr, ast.Constant) and isinstance(expr.value, (str, bytes, int, float, bool)):
            return frozenset((BUILTIN_TYPE_TAG,))
        if isinstance(expr, ast.Name):
            local_t = name_types.get(id(expr))
            if local_t:
                return local_t
            owner = scope.binding_scope(expr.id)
            atoms = self.binding_index.resolve_name_node(rel, expr, scope) if owner is not None else frozenset()
            if (owner is None or (owner.kind == _callsites.SCOPE_CLASS and not atoms)) and (
                expr.id in BUILTIN_CONSTRUCTORS or expr.id in BUILTIN_ANNOTATIONS or expr.id == "object"
            ):
                return frozenset((BUILTIN_TYPE_TAG,))
            cls_set = frozenset(a.target for a in atoms if a.kind == "class" and a.target in self.all_classes)
            if cls_set:
                return cls_set
            if owner is not None and owner.kind == _callsites.SCOPE_MODULE:
                mod_name = _callsites.module_name_from_rel(rel)
                dd_t = self._module_defaultdict_types.get(mod_name, {}).get(expr.id)
                if dd_t:
                    return dd_t
                raw_atoms = self.binding_index.raw_name_bindings(rel, expr, scope)
                dd_out: Set[str] = set()
                for atom in raw_atoms:
                    if atom.kind == "import_attr":
                        dd_out.update(self._module_defaultdict_types.get(atom.target, {}).get(atom.attr, ()))
                if dd_out:
                    return frozenset(dd_out)
            return frozenset()
        if isinstance(expr, ast.Subscript):
            generic_cls = self._resolve_subscript_constructor_classes(rel, expr, scope)
            if generic_cls:
                return generic_cls
            vcls = self._expr_classes(rel, current_cls, expr.value, name_types, scope, fscope, self_types)
            sub_out: Set[str] = set()
            for c in vcls:
                elem = _defaultdict_elem_class(c)
                if elem is not None:
                    sub_out.add(elem)
                elif c == BUILTIN_TYPE_TAG:
                    sub_out.add(BUILTIN_TYPE_TAG)
            return frozenset(sub_out)
        if isinstance(expr, ast.IfExp):
            left = self._expr_classes(rel, current_cls, expr.body, name_types, scope, fscope, self_types)
            right = self._expr_classes(rel, current_cls, expr.orelse, name_types, scope, fscope, self_types)
            return left | right
        if isinstance(expr, ast.BoolOp):
            out: Set[str] = set()
            for val in expr.values:
                out.update(self._expr_classes(rel, current_cls, val, name_types, scope, fscope, self_types))
            return frozenset(out)
        if isinstance(expr, ast.Attribute):
            if self._is_unshadowed_super_call(expr.value, scope):
                assert isinstance(expr.value, ast.Call)
                pairs, _ = self._resolve_super_pairs(
                    rel, current_cls, expr.value, name_types, scope, fscope, self_types
                )
                attr_out: Set[str] = set()
                for rcls, acls in pairs:
                    attr_out.update(self._lookup_attr_types(rcls, expr.attr, start_after=acls))
                return frozenset(attr_out)
            mod_atoms = self.binding_index.resolve_expr_atoms(rel, expr, scope)
            mod_cls = {a.target for a in mod_atoms if a.kind == "class" and a.target in self.all_classes}
            if mod_cls:
                return frozenset(mod_cls)
            if mod_atoms and all(self._is_external(a) for a in mod_atoms):
                return frozenset((BUILTIN_TYPE_TAG,))
            base_atoms = self.binding_index.resolve_expr_atoms(rel, expr.value, scope)
            if base_atoms and all(a.kind == "import_module" for a in base_atoms):
                dd_out = set()
                for atom in base_atoms:
                    dd_out.update(self._module_defaultdict_types.get(atom.target, {}).get(expr.attr, ()))
                if dd_out:
                    return frozenset(dd_out)
            cls_objs, instances, has_builtin = self._split_receiver_classes(
                rel, current_cls, expr.value, name_types, scope, fscope, self_types
            )
            attr_out = set()
            if has_builtin:
                attr_out.add(BUILTIN_TYPE_TAG)
            for ccls in cls_objs:
                attr_out.update(self._lookup_attr_types(ccls, expr.attr, is_class_obj=True))
            for icls in instances:
                attr_out.update(self._lookup_attr_types(icls, expr.attr, is_class_obj=False))
            return frozenset(attr_out)
        if isinstance(expr, ast.Call):
            return self._call_expr_classes(rel, current_cls, expr, name_types, scope, fscope, self_types)
        return frozenset()

    def _is_builtin_container_expr(self, expr: ast.expr) -> bool:
        if isinstance(expr, ast.Subscript):
            return True
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
            return expr.func.attr in _CONTAINER_CHAIN_METHODS
        return False

    def _collect_property_reads(
        self,
        qual: str,
        rel: str,
        current_cls: Optional[str],
        body: _callsites.RuntimeBody,
        name_types: Dict[int, FrozenSet[str]],
        fscope: _callsites.LexicalScope,
        node_scopes: Dict[int, _callsites.LexicalScope],
        self_types: FrozenSet[str],
    ) -> List[Edge]:
        if not self.property_names:
            return []
        call_funcs = {id(call.func) for call in body.calls}
        edges: List[Edge] = []
        seen_keys: Set[Tuple[str, bool]] = set()
        for sub in body.attributes:
            if id(sub) in call_funcs or sub.attr not in self.property_names:
                continue
            attr_scope = node_scopes[id(sub)]
            if self._is_unshadowed_super_call(sub.value, attr_scope):
                assert isinstance(sub.value, ast.Call)
                pairs, has_unknown = self._resolve_super_pairs(
                    rel, current_cls, sub.value, name_types, attr_scope, fscope, self_types
                )
                targets: Set[str] = set()
                for rcls, acls in pairs:
                    for member in self.lookup_members(rcls, sub.attr, start_after=acls):
                        if member.kind == "property" and member.qual and member.qual != qual:
                            targets.add(member.qual)
                amb = has_unknown or len(targets) > 1
                for target in sorted(targets):
                    key = (target, amb)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        edges.append({"from": qual, "to": target, "kind": "typed", "ambiguous": amb})
                continue
            rclasses = self._expr_classes(rel, current_cls, sub.value, name_types, attr_scope, fscope, self_types)
            first_party = sorted(c for c in rclasses if not _is_builtin_like(c))
            if not first_party:
                continue
            targets = set()
            for rcls in first_party:
                for member in self.lookup_members(rcls, sub.attr):
                    if member.kind == "property" and member.qual and member.qual != qual:
                        targets.add(member.qual)
            amb = any(_is_builtin_like(c) for c in rclasses) or len(targets) > 1
            for target in sorted(targets):
                key = (target, amb)
                if key not in seen_keys:
                    seen_keys.add(key)
                    edges.append({"from": qual, "to": target, "kind": "typed", "ambiguous": amb})
        return edges

    def visible_imports(self, rel: str, qual: str) -> Dict[str, str]:
        """返回当前函数在运行期可见的模块/符号导入映射，供未消解属性候选过滤私有名。"""
        out: Dict[str, str] = {}
        mod_scope = self.binding_index.module_scopes[rel][id(self.parsed_by_rel[rel].tree)]
        fscope = self._function_scope(self.all_funcs[qual])
        for scope in (mod_scope, fscope):
            for name, atoms in scope.final_bindings.items():
                for atom in atoms:
                    if atom.kind == "import_module":
                        out[name] = atom.target
                    elif atom.kind == "import_attr":
                        out[name] = f"{atom.target}.{atom.attr}" if atom.target else atom.attr
        return out

    def resolve_attr_calls(
        self,
        qual: str,
        info: Dict[str, Any],
        calls: Sequence[AttrCallSite],
    ) -> Tuple[List[Edge], Set[int]]:
        """Tier 1：按 AST 调用点身份消解属性方法调用与 @property 访问。"""
        rel = info["rel"]
        current_cls = f"{rel}::{info['cls']}" if info["cls"] else None
        is_method = bool(info["cls"] and not info["nested"])
        self_types = self._self_receiver_types(qual, current_cls, is_method, for_propagation=False)
        fscope = self._function_scope(info)
        sites = self.scoped_sites[qual]
        if self._final_type_memo is None:
            self._final_type_memo = _TypeMemo(for_propagation=False)
        name_types = self._compute_function_types(info, qual, self._final_type_memo)
        typed_edges: List[Edge] = self._collect_property_reads(
            qual, rel, current_cls, info["body"], name_types, fscope, sites.node_scopes, self_types
        )
        resolved: Set[int] = set()
        for call_node, cscope in calls:
            attr_node = call_node.func
            assert isinstance(attr_node, ast.Attribute)
            recv_expr = attr_node.value
            method_name = attr_node.attr
            if self._is_unshadowed_super_call(recv_expr, cscope):
                assert isinstance(recv_expr, ast.Call)
                pairs, has_unknown = self._resolve_super_pairs(
                    rel, current_cls, recv_expr, name_types, cscope, fscope, self_types
                )
                targets: Set[str] = set()
                for rcls, acls in pairs:
                    for member in self.lookup_members(rcls, method_name, start_after=acls):
                        if (
                            member.kind in ("method", "bound_classmethod", "property")
                            and member.qual
                            and member.qual != qual
                        ):
                            targets.add(member.qual)
                amb = has_unknown or len(targets) > 1
                for target in sorted(targets):
                    typed_edges.append({"from": qual, "to": target, "kind": "typed", "ambiguous": amb})
                resolved.add(id(call_node))
                continue
            recv_atoms = self.binding_index.resolve_expr_atoms(rel, recv_expr, cscope)
            if recv_atoms and all(self._is_external(a) for a in recv_atoms):
                resolved.add(id(call_node))
                continue
            cls_objs, instances, has_builtin = self._split_receiver_classes(
                rel, current_cls, recv_expr, name_types, cscope, fscope, self_types
            )
            if not cls_objs and not instances:
                if has_builtin or (self._is_builtin_container_expr(recv_expr) and method_name in CONTAINER_METHODS):
                    resolved.add(id(call_node))
                continue
            targets = set()
            all_handled = True
            for is_cls_obj, pool in ((True, cls_objs), (False, instances)):
                for rcls in sorted(pool):
                    members = self.lookup_members(rcls, method_name)
                    if members:
                        saw_attr = False
                        for member in members:
                            if (
                                member.kind in ("method", "bound_classmethod", "property")
                                and member.qual
                                and member.qual != qual
                            ):
                                targets.add(member.qual)
                            elif member.kind == "attr":
                                saw_attr = True
                        if saw_attr:
                            for cqual, _crset, _cfixed in self._callable_attr_targets(
                                rcls, method_name, is_class_obj=is_cls_obj
                            ):
                                if cqual != qual:
                                    targets.add(cqual)
                    elif not is_cls_obj and self._has_instance_attr(rcls, method_name):
                        for cqual, _crset, _cfixed in self._callable_attr_targets(
                            rcls, method_name, is_class_obj=False
                        ):
                            if cqual != qual:
                                targets.add(cqual)
                    else:
                        all_handled = False
            amb = has_builtin or (not all_handled) or len(targets) > 1
            for target in sorted(targets):
                typed_edges.append({"from": qual, "to": target, "kind": "typed", "ambiguous": amb})
            if all_handled:
                resolved.add(id(call_node))
        return typed_edges, resolved


# ---------------------------------------------------------------------------
# Tier 2（重型档）：融合 SCIP 索引 + sys.setprofile 运行时调用边
# ---------------------------------------------------------------------------


def apply_deep_resolution(
    repo_root: str,
    edges: List[Edge],
    all_funcs: Dict[str, Dict[str, Any]],
    *,
    scip_index_path: Optional[str] = None,
    runtime_edges_path: Optional[str] = None,
) -> Tuple[List[Edge], Dict[str, int]]:
    """Tier 2：用 SCIP 索引和/或运行时调用边将模糊边升级为确信边，并剔除同调用点假候选。"""
    stats = {
        "scip_promoted": 0,
        "scip_pruned_false_candidates": 0,
        "runtime_promoted": 0,
        "runtime_added_dynamic": 0,
    }
    confirmed_pairs: Set[Tuple[str, str]] = set()
    confirmed_attr_names: Set[Tuple[str, str]] = set()

    if scip_index_path and os.path.isfile(scip_index_path):
        scip_pairs, scip_external_attrs = _extract_scip_call_pairs(repo_root, scip_index_path, all_funcs)
        for src, dst in scip_pairs:
            confirmed_pairs.add((src, dst))
            method_name = dst.split("::")[-1].split(".")[-1]
            confirmed_attr_names.add((src, method_name))
        confirmed_attr_names.update(scip_external_attrs)

    runtime_pairs: Set[Tuple[str, str]] = set()
    if runtime_edges_path and os.path.isfile(runtime_edges_path):
        with open(runtime_edges_path, encoding="utf-8") as fh:
            raw_rt = json.load(fh)
        for item in raw_rt:
            src, dst = str(item.get("from") or ""), str(item.get("to") or "")
            if src in all_funcs and dst in all_funcs and src != dst:
                runtime_pairs.add((src, dst))
                method_name = dst.split("::")[-1].split(".")[-1]
                confirmed_attr_names.add((src, method_name))

    if not confirmed_pairs and not runtime_pairs:
        return edges, stats

    existing_confident: Set[Tuple[str, str]] = {(e["from"], e["to"]) for e in edges if not e["ambiguous"]}
    new_edges: List[Edge] = []
    for edge in edges:
        pair = (edge["from"], edge["to"])
        if not edge["ambiguous"]:
            new_edges.append(edge)
            continue
        if pair in confirmed_pairs:
            new_edges.append({"from": edge["from"], "to": edge["to"], "kind": "scip", "ambiguous": False})
            existing_confident.add(pair)
            stats["scip_promoted"] += 1
        elif pair in runtime_pairs:
            new_edges.append({"from": edge["from"], "to": edge["to"], "kind": "runtime", "ambiguous": False})
            existing_confident.add(pair)
            stats["runtime_promoted"] += 1
        elif edge["kind"] == "attr":
            mname = edge["to"].split("::")[-1].split(".")[-1]
            if (edge["from"], mname) in confirmed_attr_names:
                stats["scip_pruned_false_candidates"] += 1
                continue
            new_edges.append(edge)
        else:
            new_edges.append(edge)

    for pair in sorted(runtime_pairs - existing_confident):
        new_edges.append({"from": pair[0], "to": pair[1], "kind": "runtime", "ambiguous": False})
        stats["runtime_added_dynamic"] += 1

    return new_edges, stats


def _extract_scip_call_pairs(
    repo_root: str,
    scip_index_path: str,
    all_funcs: Dict[str, Dict[str, Any]],
) -> Tuple[Set[Tuple[str, str]], Set[Tuple[str, str]]]:
    import shutil
    import subprocess

    scip_bin = shutil.which("scip") or os.path.expanduser("~/.local/bin/scip")
    if not os.path.isfile(scip_bin):
        return set(), set()
    proc = subprocess.run(
        [scip_bin, "print", "--json", scip_index_path],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return set(), set()
    try:
        payload = json.loads(proc.stdout)
        docs = payload.get("documents", []) if isinstance(payload, dict) else payload
    except ValueError:
        return set(), set()

    funcs_by_rel_name: Dict[Tuple[str, str], List[Tuple[int, int, str]]] = defaultdict(list)
    funcs_by_rel: Dict[str, List[Tuple[int, int, str]]] = defaultdict(list)
    for qual, info in all_funcs.items():
        rel = info["rel"]
        lo, hi = int(info["line"]), int(info["end"])
        funcs_by_rel_name[(rel, info["name"])].append((lo, hi, qual))
        funcs_by_rel[rel].append((lo, hi, qual))

    sym_to_qual: Dict[str, str] = {}
    doc_calibrated_spans: Dict[str, List[Tuple[int, int, str]]] = {}
    method_sym_re = re.compile(r"[/#]([A-Za-z_][A-Za-z0-9_]*)(?:\(\))?\.$")
    for doc in docs:
        rel = str(doc.get("relative_path") or doc.get("path") or "")
        def_lines_by_qual: Dict[str, int] = {}
        for occ in doc.get("occurrences") or []:
            roles = int(occ.get("symbol_roles") or occ.get("symbolRoles") or 0)
            if not (roles & 1):
                continue
            sym = str(occ.get("symbol") or "")
            m = method_sym_re.search(sym)
            if not m:
                continue
            fname = m.group(1)
            cands = funcs_by_rel_name.get((rel, fname), [])
            if not cands:
                continue
            rng = occ.get("range") or []
            scip_line = (int(rng[0]) + 1) if rng else 0
            if len(cands) == 1:
                qual = cands[0][2]
                sym_to_qual[sym] = qual
                if scip_line:
                    def_lines_by_qual[qual] = scip_line
            elif scip_line:
                best = min(cands, key=lambda item: abs(item[0] - scip_line))
                if abs(best[0] - scip_line) <= 40:
                    sym_to_qual[sym] = best[2]
                    def_lines_by_qual[best[2]] = scip_line
        calibrated: List[Tuple[int, int, str]] = []
        for lo, hi, qual in funcs_by_rel.get(rel, []):
            scip_lo = def_lines_by_qual.get(qual, lo)
            delta = scip_lo - lo
            calibrated.append((lo + delta, hi + delta, qual))
        doc_calibrated_spans[rel] = calibrated

    pairs: Set[Tuple[str, str]] = set()
    external_attrs: Set[Tuple[str, str]] = set()
    for doc in docs:
        rel = str(doc.get("relative_path") or doc.get("path") or "")
        spans = doc_calibrated_spans.get(rel) or funcs_by_rel.get(rel, [])
        if not spans:
            continue
        for occ in doc.get("occurrences") or []:
            roles = int(occ.get("symbol_roles") or occ.get("symbolRoles") or 0)
            if roles & 1:
                continue
            sym = str(occ.get("symbol") or "")
            if sym.startswith("local "):
                continue
            rng = occ.get("range") or []
            if not rng:
                continue
            line = int(rng[0]) + 1
            containing = [(hi - lo, q) for lo, hi, q in spans if lo <= line <= hi]
            if not containing:
                continue
            caller_qual = min(containing)[1]
            target_qual = sym_to_qual.get(sym)
            if target_qual and target_qual != caller_qual:
                pairs.add((caller_qual, target_qual))
            elif "#" in sym:
                m = method_sym_re.search(sym)
                if m:
                    external_attrs.add((caller_qual, m.group(1)))
    return pairs, external_attrs
