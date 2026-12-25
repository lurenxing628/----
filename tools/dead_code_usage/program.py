"""被扫描代码的静态结构：模块、函数、类、Python 3.8.10 泛型基类展开、C3 线性化与唯一类成员命名空间。

每个类在完成父类展开与 C3 线性化后，按父类优先拓扑序及类体运行期执行顺序登记唯一成员表
``ClassInfo.members``，独立区分数据描述符 ``GETTER`` 与非数据描述符 ``CACHED_PROPERTY``；
所有读、写、删、隐式协议、``super()``、构造器与外部回调统一经 ``resolve_member`` 服从 MRO 首提供者。
"""

from __future__ import annotations

import ast
import builtins
import itertools
from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple, Union

from .ast_nodes import COMPREHENSION_NODES, FUNCTION_NODES, lambda_label, subscript_index
from .binder import FieldSpec, Signature, signature_of
from .imports import CLASS, DEF, EXTERNAL, MODULE, ModuleIndex, ModuleInfo, Symbol, is_overload_stub
from .model import FunctionRecord, rel_join
from .protocols import TRANSPARENT_DECORATORS
from .scope import CLASS as CLASS_SCOPE
from .scope import FUNCTION as FUNCTION_SCOPE
from .scope import MODULE as MODULE_SCOPE
from .scope import Scope
from .source_ast import iter_signature_annotations, parse_source, runtime_if_branches
from .values import EMPTY, ClassObj, ExternalRef, Func, ModuleRef, Values

BUILTIN_NAMES = frozenset(dir(builtins))
FUNCTION = "function"
METHOD = "method"
STATIC = "staticmethod"
CLASSMETHOD = "classmethod"
GETTER = "property"
CACHED_PROPERTY = "cached_property"
SETTER = "setter"
DELETER = "deleter"
LAMBDA = "lambda"
ATTR = "attr"
GENERATED_INIT = "generated_init"
EXTERNAL_MEMBER = "external"

_KIND_BY_DECORATOR = {
    "builtins.staticmethod": STATIC,
    "builtins.classmethod": CLASSMETHOD,
    "builtins.property": GETTER,
    "functools.cached_property": CACHED_PROPERTY,
}
_GENERIC_SYM = "typing.Generic"
_PROTOCOL_SYMS = frozenset({"typing.Protocol", "typing_extensions.Protocol"})
_CLASSVAR_SYMS = frozenset({"typing.ClassVar", "typing_extensions.ClassVar"})
_INITVAR_SYMS = frozenset({"dataclasses.InitVar", "typing.InitVar"})
_MAX_MRO_BRANCHES = 64

FunctionNode = Union[ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda]


class FunctionInfo:
    def __init__(
        self, qual: str, name: str, module: ModuleInfo, node: FunctionNode, owner: Optional[ClassInfo]
    ) -> None:
        self.qual = qual
        self.name = name
        self.module = module
        self.rel = module.rel
        self.node = node
        self.args = node.args
        self.scope: Scope = module.scopes[id(node)]
        self.owner = owner
        self.kind = LAMBDA if isinstance(node, ast.Lambda) else FUNCTION
        self.signature: Optional[Signature] = None
        self.is_generator = False
        self.has_enclosing_function = False
        self.is_abstract_interface = False
        self.free_vars: FrozenSet[Tuple[int, str]] = frozenset()
        self.nonlocal_writes: FrozenSet[Tuple[int, str]] = frozenset()


@dataclass(frozen=True)
class ClassMember:
    """类命名空间中单个名字的唯一成员定义，按 MRO 首提供者统一消费。"""

    kind: str  # METHOD | STATIC | CLASSMETHOD | GETTER | CACHED_PROPERTY | ATTR | GENERATED_INIT | EXTERNAL_MEMBER
    owner: str
    function: Optional[FunctionInfo] = None
    getter: Optional[FunctionInfo] = None
    setter: Optional[FunctionInfo] = None
    deleter: Optional[FunctionInfo] = None


@dataclass(frozen=True)
class _RawBase:
    """类定义原始基类元组中的一项，保留 Python 3.8.10 ``__mro_entries__`` 展开所需的全部原始信息。"""

    origin: str
    is_subscript: bool
    subscript_key: Optional[str]
    is_ext_alias: bool
    ext_has_name: bool
    ext_has_open_params: bool
    is_bare_protocol: bool
    is_generic_origin: bool
    is_local: bool


class ClassInfo:
    def __init__(self, cid: str, module: ModuleInfo, node: ast.ClassDef) -> None:
        self.cid = cid
        self.module = module
        self.rel = module.rel
        self.node = node
        self.name = node.name
        self.members: Dict[str, Tuple[ClassMember, ...]] = {}
        self.raw_base_slots: Tuple[Tuple[_RawBase, ...], ...] = ()
        self.fields: List[FieldSpec] = []
        self.removed_field_attrs: Set[str] = set()
        self.is_dataclass = False
        self.generated_init = False
        self.is_namedtuple = False
        self.mros: Tuple[Tuple[str, ...], ...] = ()


def _has_property_accessor_decorator(node: ast.AST) -> bool:
    if not isinstance(node, FUNCTION_NODES):
        return False
    return any(isinstance(dec, ast.Attribute) and dec.attr in ("setter", "deleter") for dec in node.decorator_list)


def _c3_merge(cid: str, bases: Sequence[str], base_mros: Sequence[Sequence[str]]) -> Optional[Tuple[str, ...]]:
    if len(set(bases)) != len(bases):
        return None
    sequences = [list(seq) for seq in base_mros if seq] + [list(bases)]
    result = [cid]
    while any(sequences):
        for sequence in sequences:
            if sequence and not any(sequence[0] in other[1:] for other in sequences):
                head = sequence[0]
                break
        else:
            return None
        result.append(head)
        for sequence in sequences:
            if sequence and sequence[0] == head:
                sequence.pop(0)
    if result[-1] != "builtins.object":
        result.append("builtins.object")
    return tuple(result)


class Program:
    def __init__(self, repo_root: str, records: Dict[str, FunctionRecord], rels: Sequence[str]) -> None:
        modules = []
        for rel in rels:
            with open(rel_join(repo_root, rel), encoding="utf-8") as handle:
                parsed = parse_source(handle.read(), rel, type_comments=True)
                modules.append(ModuleInfo(rel, parsed))
        self.index = ModuleIndex(modules, repo_root)
        self.modules = self.index.by_rel
        self._record_quals = {(record.rel, record.line, record.name): record.qual for record in records.values()}
        self._seen_quals: Set[str] = set()
        self.functions: Dict[int, FunctionInfo] = {}
        self.by_qual: Dict[str, FunctionInfo] = {}
        self.classes: Dict[str, ClassInfo] = {}
        self.class_by_node: Dict[int, ClassInfo] = {}
        self._members_cache: Dict[Tuple[str, str, Optional[str]], Tuple[ClassMember, ...]] = {}
        self._populated_members: Set[str] = set()
        self._populating_members: Set[str] = set()
        self.nonlocal_mutated_scopes: Dict[int, FrozenSet[str]] = {}
        for info in modules:
            self._collect_top_classes(info, info.tree.body)
            self._index_nodes(info, info.tree.body, "", None)
        for cls in self.classes.values():
            self._collect_class_metadata(cls)
        ordered_cids: List[str] = []
        for cid in self.classes:
            self._resolve_class_mro(cid, (), ordered_cids)
        nl_by_scope: Dict[int, Set[str]] = {}
        for function in self.functions.values():
            self._resolve_function_kind(function)
            function.has_enclosing_function = _has_enclosing_function(function)
            function.free_vars, function.nonlocal_writes = _collect_free_and_nonlocal(function)
            for scope_id, name in function.nonlocal_writes:
                nl_by_scope.setdefault(scope_id, set()).add(name)
        self.nonlocal_mutated_scopes = {sid: frozenset(names) for sid, names in nl_by_scope.items()}
        for cid in ordered_cids:
            self._ensure_class_members(cid)
        self._members_cache.clear()
        for function in self.functions.values():
            self._resolve_function_signature(function)
            if function.kind not in (SETTER, DELETER):
                self.by_qual[function.qual] = function
        for function in self.functions.values():
            self.by_qual.setdefault(function.qual, function)

    # --- 索引 -------------------------------------------------------------------------------------------

    def _collect_top_classes(self, info: ModuleInfo, stmts: Iterable[ast.stmt]) -> None:
        for node in stmts:
            if isinstance(node, ast.ClassDef):
                base_cid = f"{info.rel}::{node.name}"
                cid = base_cid if base_cid not in self.classes else f"{base_cid}@{node.lineno}"
                if cid in self.classes:
                    cid = f"{base_cid}@{node.lineno}:{node.col_offset}"
                cls = ClassInfo(cid, info, node)
                self.classes[cls.cid] = cls
                self.class_by_node[id(node)] = cls
            elif isinstance(node, ast.If):
                for branch in runtime_if_branches(node, info.tc_ifs):
                    self._collect_top_classes(info, branch)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                self._collect_top_classes(info, node.body)
                self._collect_top_classes(info, node.orelse)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                self._collect_top_classes(info, node.body)
            elif isinstance(node, ast.Try):
                for branch in (node.body, node.orelse, node.finalbody, *(h.body for h in node.handlers)):
                    self._collect_top_classes(info, branch)

    def _index_nodes(self, info: ModuleInfo, nodes: Iterable[ast.AST], prefix: str, owner: Optional[ClassInfo]) -> None:
        for child in nodes:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                label = lambda_label(child) if isinstance(child, ast.Lambda) else child.name
                if is_overload_stub(info, child):
                    qual = f"{info.rel}::{prefix}{label}@overload:{child.lineno}"
                else:
                    rec_qual = self._record_quals.get((info.rel, child.lineno, label))
                    if rec_qual is not None:
                        qual = rec_qual
                    else:
                        base_qual = f"{info.rel}::{prefix}{label}"
                        if base_qual in self._seen_quals and not _has_property_accessor_decorator(child):
                            qual = f"{base_qual}@{child.lineno}"
                            if qual in self._seen_quals:
                                qual = f"{base_qual}@{child.lineno}:{child.col_offset}"
                        else:
                            qual = base_qual
                self._seen_quals.add(qual)
                self.functions[id(child)] = FunctionInfo(qual, label, info, child, owner)
                outer: List[ast.AST] = [
                    *child.args.defaults,
                    *(value for value in child.args.kw_defaults if value is not None),
                ]
                if not isinstance(child, ast.Lambda):
                    outer.extend(child.decorator_list)
                    if not info.has_future_annotations:
                        outer.extend(expr for _arg, expr in iter_signature_annotations(child))
                self._index_nodes(info, outer, prefix, None)
                body: List[ast.AST] = [child.body] if isinstance(child, ast.Lambda) else list(child.body)
                local_prefix = qual.split("::", 1)[1]
                self._index_nodes(info, body, f"{local_prefix}.<locals>.", None)
            elif isinstance(child, ast.ClassDef):
                self._index_nodes(
                    info,
                    [*child.decorator_list, *child.bases, *(keyword.value for keyword in child.keywords)],
                    prefix,
                    None,
                )
                cls = self.class_by_node.get(id(child))
                cls_prefix = cls.cid.split("::", 1)[1] if cls is not None else f"{prefix}{child.name}"
                self._index_nodes(info, child.body, f"{cls_prefix}.", cls)
            elif isinstance(child, ast.If):
                if id(child) not in info.tc_ifs:
                    self._index_nodes(info, [child.test], prefix, owner)
                for branch in runtime_if_branches(child, info.tc_ifs):
                    self._index_nodes(info, branch, prefix, owner)
            else:
                self._index_nodes(info, ast.iter_child_nodes(child), prefix, owner)

    # --- A2-01 / A5-2.2：多候选基类展开与分支独立 C3 ----------------------------------------------------

    def _collect_class_metadata(self, cls: ClassInfo) -> None:
        slots: List[Tuple[_RawBase, ...]] = []
        for base in cls.node.bases:
            is_sub = isinstance(base, ast.Subscript)
            sub_key = ast.dump(subscript_index(base), include_attributes=False) if is_sub else None
            head = base.value if is_sub else base
            candidates: List[_RawBase] = []
            for symbol in self.static_expr(cls.module.scope, cls.module, head, def_node=cls.node):
                item = self._raw_base_from_symbol(symbol, is_sub, sub_key)
                if item is not None and item not in candidates:
                    candidates.append(item)
            if candidates:
                slots.append(tuple(candidates))
        cls.raw_base_slots = tuple(slots)
        cls.is_namedtuple = any(b.origin == "typing.NamedTuple" for slot in cls.raw_base_slots for b in slot)
        for decorator in cls.node.decorator_list:
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            if any(
                symbol.module == "dataclasses.dataclass"
                for symbol in self.static_expr(cls.module.scope, cls.module, target, def_node=cls.node)
            ):
                cls.is_dataclass = True
                cls.generated_init = not (
                    isinstance(decorator, ast.Call)
                    and any(
                        kw.arg == "init" and isinstance(kw.value, ast.Constant) and kw.value.value is False
                        for kw in decorator.keywords
                    )
                )
        if cls.is_dataclass or cls.is_namedtuple:
            cls.fields = list(self._own_fields(cls, cls.node.body))

    def _raw_base_from_symbol(self, symbol: Symbol, is_sub: bool, sub_key: Optional[str]) -> Optional[_RawBase]:
        eff_sub = is_sub or symbol.is_subscript
        eff_key = sub_key if is_sub else symbol.subscript_key
        if symbol.kind == CLASS and id(symbol.node) in self.class_by_node:
            cid = self.class_by_node[id(symbol.node)].cid
            return _RawBase(cid, eff_sub, eff_key, False, False, False, False, False, True)
        if symbol.kind == EXTERNAL:
            ext_mro = self.index.externals.mro(symbol.module)
            if not ext_mro:
                return None
            origin = ext_mro[0]
            is_ext_alias, ext_has_name, ext_has_open_params = self.index.externals.generic_base_info(symbol.module)
            is_generic = origin == _GENERIC_SYM
            is_protocol = origin in _PROTOCOL_SYMS
            return _RawBase(
                origin=origin,
                is_subscript=eff_sub,
                subscript_key=eff_key,
                is_ext_alias=is_ext_alias,
                ext_has_name=ext_has_name,
                ext_has_open_params=ext_has_open_params,
                is_bare_protocol=is_protocol and not eff_sub,
                is_generic_origin=is_generic,
                is_local=False,
            )
        return None

    def _resolve_class_mro(self, cid: str, stack: Tuple[str, ...], ordered: List[str]) -> Tuple[Tuple[str, ...], ...]:
        cls = self.classes[cid]
        if cls.mros:
            return cls.mros
        if cid in stack:
            raise ValueError(f"类继承成环：{' -> '.join(stack + (cid,))}")
        next_stack = stack + (cid,)
        for slot in cls.raw_base_slots:
            for raw_base in slot:
                if raw_base.is_local:
                    self._resolve_class_mro(raw_base.origin, next_stack, ordered)
        if not cls.raw_base_slots:
            cls.mros = ((cid, "builtins.object"),)
            ordered.append(cid)
            return cls.mros
        valid_mros: List[Tuple[str, ...]] = []
        for raw_bases in itertools.islice(itertools.product(*cls.raw_base_slots), _MAX_MRO_BRANCHES):
            expanded = self._expand_raw_bases(raw_bases)
            if not expanded:
                valid_mros.append((cid, "builtins.object"))
                continue
            mro_choices = [
                self.classes[base].mros if base in self.classes else (self.index.externals.mro(base),)
                for base in expanded
            ]
            for base_mros in itertools.islice(itertools.product(*mro_choices), _MAX_MRO_BRANCHES):
                merged = _c3_merge(cid, expanded, base_mros)
                if merged is not None:
                    valid_mros.append(merged)
        if not valid_mros:
            raise ValueError(f"{cid} 的基类顺序无法线性化")
        cls.mros = tuple(dict.fromkeys(valid_mros))
        ordered.append(cid)
        return cls.mros

    def _is_generic_base(self, base: _RawBase) -> bool:
        if base.is_local:
            return any(_GENERIC_SYM in mro for mro in self.classes[base.origin].mros)
        return _GENERIC_SYM in self.index.externals.mro(base.origin)

    def _is_runtime_alias(self, base: _RawBase) -> bool:
        if base.is_ext_alias:
            return True
        if not base.is_subscript:
            return False
        if base.is_generic_origin or base.origin in _PROTOCOL_SYMS or base.ext_has_open_params:
            return True
        return base.is_local and any(_GENERIC_SYM in mro for mro in self.classes[base.origin].mros)

    def _expand_raw_bases(self, raw_bases: Tuple[_RawBase, ...]) -> List[str]:
        """按 Python 3.8.10 ``typing._GenericAlias.__mro_entries__`` 规则基于完整原始元组一次性展开直接基类。"""
        aliases = [self._is_runtime_alias(b) for b in raw_bases]
        plain_origins = {b.origin for b, is_alias in zip(raw_bases, aliases) if not is_alias}
        has_bare_protocol = any(b.is_bare_protocol for b in raw_bases)
        expanded: List[str] = []
        for idx, base in enumerate(raw_bases):
            if not aliases[idx]:
                expanded.append(base.origin)
                continue
            if base.ext_has_name:
                if base.origin not in plain_origins:
                    expanded.append(base.origin)
                right_has_generic = any(
                    aliases[j] or self._is_generic_base(raw_bases[j]) for j in range(idx + 1, len(raw_bases))
                )
                if not right_has_generic:
                    expanded.append(_GENERIC_SYM)
                continue
            if base.is_generic_origin:
                right_other_alias = any(
                    aliases[j]
                    and not (raw_bases[j].is_generic_origin and raw_bases[j].subscript_key == base.subscript_key)
                    for j in range(idx + 1, len(raw_bases))
                )
                if has_bare_protocol or right_other_alias:
                    continue
                expanded.append(_GENERIC_SYM)
                continue
            expanded.append(base.origin)
        return expanded

    # --- A2-02 / A5-2.4：唯一类成员命名空间与定型 FieldSpec --------------------------------------------

    def _is_dataclass_field_call(self, cls: ClassInfo, expr: Optional[ast.expr]) -> bool:
        if not cls.is_dataclass or not isinstance(expr, ast.Call):
            return False
        return any(
            symbol.module == "dataclasses.field"
            for symbol in self.static_expr(cls.module.scope, cls.module, expr.func, def_node=cls.node)
        )

    def _is_missing_expr(self, cls: ClassInfo, expr: ast.expr) -> bool:
        return any(
            symbol.module == "dataclasses.MISSING"
            for symbol in self.static_expr(cls.module.scope, cls.module, expr, def_node=cls.node)
        )

    def _own_fields(self, cls: ClassInfo, stmts: Iterable[ast.stmt]) -> Iterable[FieldSpec]:
        for node in stmts:
            if isinstance(node, ast.If):
                for branch in runtime_if_branches(node, cls.module.tc_ifs):
                    yield from self._own_fields(cls, branch)
                continue
            if not (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)):
                continue
            annotation = node.annotation.value if isinstance(node.annotation, ast.Subscript) else node.annotation
            ann_syms = self.static_expr(
                cls.module.scope, cls.module, annotation, allow_type_checking=True, def_node=cls.node
            )
            if any(symbol.module in _CLASSVAR_SYMS for symbol in ann_syms):
                continue
            is_initvar = cls.is_dataclass and any(symbol.module in _INITVAR_SYMS for symbol in ann_syms)
            value = node.value
            if self._is_dataclass_field_call(cls, value):
                assert isinstance(value, ast.Call)
                init_flag = True
                default_expr: Optional[ast.expr] = None
                factory_expr: Optional[ast.expr] = None
                for kw in value.keywords:
                    if kw.arg == "init" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                        init_flag = False
                    elif kw.arg == "default" and not self._is_missing_expr(cls, kw.value):
                        default_expr = kw.value
                    elif kw.arg == "default_factory" and not self._is_missing_expr(cls, kw.value):
                        factory_expr = kw.value
                if default_expr is None:
                    cls.removed_field_attrs.add(node.target.id)
                yield FieldSpec(
                    name=node.target.id,
                    init=init_flag,
                    is_initvar=is_initvar,
                    default_expr=default_expr,
                    factory_expr=factory_expr,
                    owner=cls.cid,
                )
            else:
                yield FieldSpec(
                    name=node.target.id,
                    init=True,
                    is_initvar=is_initvar,
                    default_expr=value,
                    factory_expr=None,
                    owner=cls.cid,
                )

    def _resolve_function_kind(self, function: FunctionInfo) -> None:
        node = function.node
        if isinstance(node, ast.Lambda):
            return
        assert isinstance(node, FUNCTION_NODES)
        outer = function.scope.parent
        assert outer is not None
        for decorator in node.decorator_list:
            for name in self.decorator_names(outer, function.module, decorator, def_node=node):
                if name in _KIND_BY_DECORATOR and function.owner is not None:
                    function.kind = _KIND_BY_DECORATOR[name]
        if function.owner is not None and function.kind == FUNCTION:
            function.kind = METHOD
        function.is_generator = function.scope.is_generator
        if function.owner is not None:
            function.is_abstract_interface = _is_abstract_interface_stub(function, self, outer)

    def _resolve_function_signature(self, function: FunctionInfo) -> None:
        node = function.node
        if isinstance(node, ast.Lambda):
            function.signature = signature_of(node.args, exact=True)
            return
        assert isinstance(node, FUNCTION_NODES)
        transparent = all(self.is_transparent(function, decorator) for decorator in node.decorator_list)
        function.signature = signature_of(node.args, exact=transparent)

    def _ensure_class_members(self, cid: str) -> None:
        if cid in self._populated_members or cid in self._populating_members:
            return
        cls = self.classes[cid]
        self._populating_members.add(cid)
        try:
            for mro in cls.mros:
                for owner in reversed(mro):
                    if owner != cid and owner in self.classes:
                        self._ensure_class_members(owner)
            self._populate_class_members(cls)
            self._populated_members.add(cid)
        finally:
            self._populating_members.discard(cid)

    def _populate_class_members(self, cls: ClassInfo) -> None:
        """按类体运行期执行顺序登记唯一成员表；``@dataclass`` 移除无 ``default`` 的 ``field()`` 临时类属性。"""
        self._scan_class_body(cls, cls.node.body)
        for fname in cls.removed_field_attrs:
            existing = cls.members.get(fname)
            if existing is not None and all(m.kind == ATTR for m in existing):
                del cls.members[fname]
        if (cls.generated_init or cls.is_namedtuple) and "__init__" not in cls.members:
            cls.members["__init__"] = (ClassMember(GENERATED_INIT, cls.cid),)

    def _scan_class_body(self, cls: ClassInfo, stmts: Iterable[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, FUNCTION_NODES):
                self._register_class_def(cls, stmt)
            elif isinstance(stmt, ast.Assign):
                members = self._resolve_class_aliases(cls, stmt.value)
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        cls.members[target.id] = members
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                cls.members[stmt.target.id] = self._resolve_class_aliases(cls, stmt.value)
            elif isinstance(stmt, ast.ClassDef):
                cls.members[stmt.name] = (ClassMember(ATTR, cls.cid),)
            elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                for alias in stmt.names:
                    if alias.name != "*":
                        cls.members[alias.asname or alias.name.split(".")[0]] = (ClassMember(ATTR, cls.cid),)
            elif isinstance(stmt, ast.Delete):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        cls.members.pop(target.id, None)
            elif isinstance(stmt, ast.If):
                for branch in runtime_if_branches(stmt, cls.module.tc_ifs):
                    self._scan_class_body(cls, branch)
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                self._scan_class_body(cls, stmt.body)
                self._scan_class_body(cls, stmt.orelse)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                self._scan_class_body(cls, stmt.body)
            elif isinstance(stmt, ast.Try):
                for branch in (stmt.body, stmt.orelse, stmt.finalbody, *(h.body for h in stmt.handlers)):
                    self._scan_class_body(cls, branch)

    def _register_class_def(self, cls: ClassInfo, stmt: Union[ast.FunctionDef, ast.AsyncFunctionDef]) -> None:
        if is_overload_stub(cls.module, stmt):
            return
        fn = self.functions[id(stmt)]
        prop_op = self._property_decorator_op(cls, stmt.decorator_list)
        if prop_op is not None:
            prev, op = prop_op
            fn.kind = SETTER if op == "setter" else DELETER
            cls.members[stmt.name] = (
                ClassMember(
                    GETTER,
                    cls.cid,
                    getter=prev.getter,
                    setter=fn if op == "setter" else prev.setter,
                    deleter=fn if op == "deleter" else prev.deleter,
                ),
            )
            return
        if fn.kind in (GETTER, CACHED_PROPERTY):
            cls.members[stmt.name] = (ClassMember(fn.kind, cls.cid, getter=fn),)
        elif fn.kind in (STATIC, CLASSMETHOD):
            cls.members[stmt.name] = (ClassMember(fn.kind, cls.cid, function=fn),)
        else:
            cls.members[stmt.name] = (ClassMember(METHOD, cls.cid, function=fn),)

    def _property_target(self, cls: ClassInfo, expr: ast.expr) -> Optional[ClassMember]:
        if isinstance(expr, ast.Name):
            for prev in cls.members.get(expr.id, ()):
                if prev.kind == GETTER:
                    return prev
            return None
        if isinstance(expr, ast.Attribute):
            symbols = self.static_expr(cls.module.scope, cls.module, expr.value, def_node=cls.node)
            if len(symbols) == 1 and symbols[0].kind == CLASS and id(symbols[0].node) in self.class_by_node:
                base_cid = self.class_by_node[id(symbols[0].node)].cid
                self._ensure_class_members(base_cid)
                for prev in self.resolve_members(base_cid, expr.attr):
                    if prev.kind == GETTER:
                        return prev
        return None

    def _property_decorator_op(
        self, cls: ClassInfo, decorators: Sequence[ast.expr]
    ) -> Optional[Tuple[ClassMember, str]]:
        for dec in decorators:
            if isinstance(dec, ast.Attribute) and dec.attr in ("setter", "deleter"):
                prev = self._property_target(cls, dec.value)
                if prev is not None:
                    return prev, dec.attr
        return None

    def _resolve_class_aliases(self, cls: ClassInfo, value: ast.expr) -> Tuple[ClassMember, ...]:
        """类体赋值右侧静态解析：支持条件表达式多候选，区分同类裸名原始描述符复制与跨类 ``X.run`` 重绑。"""
        if isinstance(value, ast.IfExp):
            body_m = self._resolve_class_aliases(cls, value.body)
            else_m = self._resolve_class_aliases(cls, value.orelse)
            return tuple(dict.fromkeys((*body_m, *else_m)))
        if isinstance(value, ast.Name) and value.id in cls.members:
            return tuple(
                ClassMember(
                    prev.kind,
                    cls.cid,
                    function=prev.function,
                    getter=prev.getter,
                    setter=prev.setter,
                    deleter=prev.deleter,
                )
                for prev in cls.members[value.id]
            )
        if isinstance(value, ast.Attribute):
            owner_syms = self.static_expr(cls.module.scope, cls.module, value.value, def_node=cls.node)
            if len(owner_syms) == 1 and owner_syms[0].kind == CLASS and id(owner_syms[0].node) in self.class_by_node:
                base_cid = self.class_by_node[id(owner_syms[0].node)].cid
                self._ensure_class_members(base_cid)
                prev_members = self.resolve_members(base_cid, value.attr)
                if prev_members:
                    mapped: List[ClassMember] = []
                    for prev in prev_members:
                        if prev.kind in (METHOD, STATIC) and prev.function is not None:
                            mapped.append(ClassMember(METHOD, cls.cid, function=prev.function))
                        elif prev.kind == CLASSMETHOD:
                            mapped.append(ClassMember(ATTR, cls.cid))
                        elif prev.kind in (GETTER, CACHED_PROPERTY):
                            mapped.append(
                                ClassMember(
                                    prev.kind,
                                    cls.cid,
                                    getter=prev.getter,
                                    setter=prev.setter,
                                    deleter=prev.deleter,
                                )
                            )
                    if mapped:
                        return tuple(dict.fromkeys(mapped))
        if isinstance(value, (ast.Name, ast.Attribute)):
            symbols = self.static_expr(cls.module.scope, cls.module, value, def_node=cls.node)
            if len(symbols) == 1 and symbols[0].kind == DEF and id(symbols[0].node) in self.functions:
                return (ClassMember(METHOD, cls.cid, function=self.functions[id(symbols[0].node)]),)
        if isinstance(value, ast.Call):
            wrapped = self._resolve_descriptor_call(cls, value)
            if wrapped:
                return wrapped
        return (ClassMember(ATTR, cls.cid),)

    def _resolve_descriptor_call(self, cls: ClassInfo, call: ast.Call) -> Tuple[ClassMember, ...]:
        names = [
            s.module
            for s in self.static_expr(cls.module.scope, cls.module, call.func, def_node=cls.node)
            if s.kind == EXTERNAL
        ]
        if len(names) != 1 or not call.args:
            return ()
        callee = names[0]
        if callee in ("builtins.staticmethod", "builtins.classmethod"):
            kind = STATIC if callee == "builtins.staticmethod" else CLASSMETHOD
            wrapped = [
                ClassMember(kind, cls.cid, function=inner.function)
                for inner in self._resolve_class_aliases(cls, call.args[0])
                if inner.function is not None
            ]
            return tuple(dict.fromkeys(wrapped))
        if callee == "builtins.property":
            getter = self._alias_function(cls, call.args[0])
            setter = self._alias_function(cls, call.args[1]) if len(call.args) >= 2 else None
            deleter = self._alias_function(cls, call.args[2]) if len(call.args) >= 3 else None
            if getter is not None or setter is not None or deleter is not None:
                return (ClassMember(GETTER, cls.cid, getter=getter, setter=setter, deleter=deleter),)
        return ()

    def _alias_function(self, cls: ClassInfo, expr: ast.expr) -> Optional[FunctionInfo]:
        members = self._resolve_class_aliases(cls, expr)
        return members[0].function if len(members) == 1 else None

    def is_transparent(
        self,
        function: FunctionInfo,
        decorator: ast.expr,
        *,
        callees: Optional[Values] = None,
    ) -> bool:
        """装饰后仍按原名、原签名调用（property、staticmethod、lru_cache 等，及同类/跨类 property setter/deleter）。"""
        if (
            function.owner is not None
            and isinstance(decorator, ast.Attribute)
            and decorator.attr in ("setter", "deleter")
            and self._property_target(function.owner, decorator.value) is not None
        ):
            return True
        if callees:
            return all(isinstance(v, ExternalRef) and v.name in TRANSPARENT_DECORATORS for v in callees)
        outer = function.scope.parent
        assert outer is not None
        if function.has_enclosing_function and _uses_mutated_module_binding(outer, function.module, decorator):
            return False
        names = self.decorator_names(outer, function.module, decorator, def_node=function.node)
        return bool(names) and all(name in TRANSPARENT_DECORATORS for name in names)

    # --- 静态解析与唯一成员查找 -------------------------------------------------------------------------

    def static_name(
        self,
        scope: Scope,
        module: ModuleInfo,
        name: str,
        *,
        allow_type_checking: bool = False,
        def_node: Optional[ast.AST] = None,
        allow_forward: bool = False,
    ) -> Tuple[Symbol, ...]:
        """名字在 scope 里的静态符号：只认模块级绑定与内置名；函数局部名不做静态解析。"""
        owner = scope.binding_scope(name)
        if owner is None:
            return (Symbol(EXTERNAL, self.index.externals.builtin(name), ""),) if name in BUILTIN_NAMES else ()
        if owner.parent is None:
            env = module.def_envs.get(id(def_node)) if def_node is not None else None
            if env is not None:
                return self.index.resolve_in_env(
                    module,
                    env,
                    name,
                    allow_type_checking=allow_type_checking,
                    allow_forward=allow_forward,
                )
            return self.index.module_symbols(module.name, name, allow_type_checking=allow_type_checking)
        return ()

    def static_expr(
        self,
        scope: Scope,
        module: ModuleInfo,
        node: ast.AST,
        *,
        allow_type_checking: bool = False,
        def_node: Optional[ast.AST] = None,
        allow_forward: bool = False,
    ) -> Tuple[Symbol, ...]:
        if isinstance(node, ast.IfExp):
            body_syms = self.static_expr(
                scope,
                module,
                node.body,
                allow_type_checking=allow_type_checking,
                def_node=def_node,
                allow_forward=allow_forward,
            )
            else_syms = self.static_expr(
                scope,
                module,
                node.orelse,
                allow_type_checking=allow_type_checking,
                def_node=def_node,
                allow_forward=allow_forward,
            )
            return tuple(dict.fromkeys((*body_syms, *else_syms)))
        if isinstance(node, ast.Subscript):
            sub_key = ast.dump(subscript_index(node), include_attributes=False)
            base_syms = self.static_expr(
                scope,
                module,
                node.value,
                allow_type_checking=allow_type_checking,
                def_node=def_node,
                allow_forward=allow_forward,
            )
            return tuple(
                Symbol(sym.kind, sym.module, sym.name, sym.node, is_subscript=True, subscript_key=sub_key)
                for sym in base_syms
            )
        if isinstance(node, ast.Name):
            return self.static_name(
                scope,
                module,
                node.id,
                allow_type_checking=allow_type_checking,
                def_node=def_node,
                allow_forward=allow_forward,
            )
        if isinstance(node, ast.Attribute):
            found: List[Symbol] = []
            for symbol in self.static_expr(
                scope,
                module,
                node.value,
                allow_type_checking=allow_type_checking,
                def_node=def_node,
                allow_forward=allow_forward,
            ):
                if symbol.kind == MODULE:
                    found.extend(
                        self.index.module_symbols(symbol.module, node.attr, allow_type_checking=allow_type_checking)
                    )
                elif symbol.kind == EXTERNAL:
                    attribute = self.index.externals.attribute(symbol.module, node.attr)
                    if attribute is not None:
                        found.append(Symbol(EXTERNAL, attribute, ""))
            return tuple(found)
        return ()

    def decorator_names(
        self, scope: Scope, module: ModuleInfo, decorator: ast.expr, *, def_node: Optional[ast.AST] = None
    ) -> List[str]:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        return [
            symbol.module
            for symbol in self.static_expr(scope, module, target, def_node=def_node)
            if symbol.kind == EXTERNAL
        ]

    def symbol_values(self, symbols: Iterable[Symbol]) -> Values:
        values = set()
        for symbol in symbols:
            if symbol.kind == DEF:
                values.add(Func(self.functions[id(symbol.node)].qual))
            elif symbol.kind == CLASS:
                cls = self.class_by_node.get(id(symbol.node))
                if cls is not None:
                    values.add(ClassObj(cls.cid))
            elif symbol.kind == MODULE:
                values.add(ModuleRef(symbol.module))
            elif symbol.kind == EXTERNAL:
                values.add(ExternalRef(symbol.module))
        return frozenset(values) if values else EMPTY

    def resolve_on_mro(self, owners: Sequence[str], name: str) -> Tuple[ClassMember, ...]:
        """在单条 MRO（或其切片）上查找成员首提供者（条件别名返回多候选元组）。"""
        for owner in owners:
            cls = self.classes.get(owner)
            if cls is not None:
                members = cls.members.get(name)
                if members is not None:
                    return members
            elif self.index.externals.defines(owner, name):
                return (ClassMember(EXTERNAL_MEMBER, owner),)
        return ()

    def resolve_members(self, cid: str, name: str, start_after: Optional[str] = None) -> Tuple[ClassMember, ...]:
        """沿所有合法分支 MRO 各自查找成员首提供者后合并（单候选分支时零额外开销）。"""
        key = (cid, name, start_after)
        cache = self._members_cache
        if key in cache:
            return cache[key]
        found: List[ClassMember] = []
        for mro in self.classes[cid].mros:
            if start_after is None:
                owners: Sequence[str] = mro
            elif start_after in mro:
                owners = mro[mro.index(start_after) + 1 :]
            else:
                continue
            for member in self.resolve_on_mro(owners, name):
                if member not in found:
                    found.append(member)
        result = tuple(found)
        if not self._populating_members:
            cache[key] = result
        return result

    def all_mro_owners(self, cid: str) -> FrozenSet[str]:
        return frozenset(owner for mro in self.classes[cid].mros for owner in mro)

    def external_ancestry(self, cid: str) -> FrozenSet[str]:
        return frozenset(owner for mro in self.classes[cid].mros for owner in mro if owner not in self.classes)

    def all_fields(self, cid: str) -> List[FieldSpec]:
        fields: Dict[str, FieldSpec] = {}
        for mro in self.classes[cid].mros:
            for owner in reversed(mro):
                cls = self.classes.get(owner)
                if cls is None:
                    continue
                for spec in cls.fields:
                    fields[spec.name] = spec
        return list(fields.values())

    def init_fields(self, cid: str) -> List[FieldSpec]:
        return [spec for spec in self.all_fields(cid) if spec.init]


def _is_abstract_interface_stub(function: FunctionInfo, program: Program, outer: Scope) -> bool:
    """判断方法是否为纯抽象接口声明（``@abstractmethod`` 或函数体仅可选 docstring + ``raise NotImplementedError``）。"""
    node = function.node
    if not isinstance(node, FUNCTION_NODES):
        return False
    for decorator in node.decorator_list:
        if "abc.abstractmethod" in program.decorator_names(outer, function.module, decorator, def_node=node):
            return True
    stmts = list(node.body)
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        stmts = stmts[1:]
    if len(stmts) != 1 or not isinstance(stmts[0], ast.Raise) or stmts[0].exc is None:
        return False
    exc = stmts[0].exc
    target = exc.func if isinstance(exc, ast.Call) else exc
    return isinstance(target, ast.Name) and target.id == "NotImplementedError"


def _uses_mutated_module_binding(scope: Scope, module: ModuleInfo, decorator: ast.expr) -> bool:
    """判断装饰器表达式是否引用了在模块中可重绑的全局名（禁止嵌套函数凭旧定义快照跳过用户装饰器）。"""
    target: ast.expr = decorator.func if isinstance(decorator, ast.Call) else decorator
    while isinstance(target, ast.Attribute):
        target = target.value
    if not isinstance(target, ast.Name):
        return False
    owner = scope.binding_scope(target.id)
    return owner is module.scope and target.id in module.mutated_globals


def _has_enclosing_function(function: FunctionInfo) -> bool:
    cur = function.scope.parent
    while cur is not None:
        if cur.kind == FUNCTION_SCOPE:
            return True
        cur = cur.parent
    return False


def _collect_free_and_nonlocal(
    function: FunctionInfo,
) -> Tuple[FrozenSet[Tuple[int, str]], FrozenSet[Tuple[int, str]]]:
    """收集函数体直接读取的自由变量（含类体同名回退与嵌套函数即时注解）以及写入的外层 ``nonlocal`` 变量。"""
    found: Set[Tuple[int, str]] = set()
    nl_writes: Set[Tuple[int, str]] = set()
    scopes = function.module.scopes
    tc_ifs = function.module.tc_ifs
    fn_scope = function.scope
    mod_scope = function.module.scope
    eager_annotations = not function.module.has_future_annotations

    def visit(node: ast.AST, cur_scope: Scope) -> None:
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                owner = cur_scope.binding_scope(node.id)
                if owner is not None and owner is not fn_scope:
                    if owner.kind == CLASS_SCOPE:
                        if node.id in function.module.mutated_globals and mod_scope.binding_scope(node.id) is mod_scope:
                            found.add((id(mod_scope.node), node.id))
                        return
                    if owner.kind == MODULE_SCOPE and node.id not in function.module.mutated_globals:
                        return
                    if not _is_inside_scope(owner, fn_scope):
                        found.add((id(owner.node), node.id))
            elif isinstance(node.ctx, (ast.Store, ast.Del)):
                owner = cur_scope.binding_scope(node.id)
                if (
                    owner is not None
                    and owner is not fn_scope
                    and owner.kind not in (MODULE_SCOPE, CLASS_SCOPE)
                    and not _is_inside_scope(owner, fn_scope)
                ):
                    nl_writes.add((id(owner.node), node.id))
            return
        if isinstance(node, FUNCTION_NODES):
            parts: List[ast.AST] = [
                *node.decorator_list,
                *node.args.defaults,
                *(v for v in node.args.kw_defaults if v is not None),
            ]
            if eager_annotations:
                parts.extend(expr for _arg, expr in iter_signature_annotations(node))
            for part in parts:
                visit(part, cur_scope)
            return
        if isinstance(node, ast.Lambda):
            for part in (*node.args.defaults, *(v for v in node.args.kw_defaults if v is not None)):
                visit(part, cur_scope)
            return
        if isinstance(node, ast.ClassDef):
            for part in (*node.decorator_list, *node.bases, *(kw.value for kw in node.keywords)):
                visit(part, cur_scope)
            cls_scope = scopes[id(node)]
            for stmt in node.body:
                visit(stmt, cls_scope)
            return
        if isinstance(node, COMPREHENSION_NODES):
            visit(node.generators[0].iter, cur_scope)
            comp_scope = scopes[id(node)]
            for idx, gen in enumerate(node.generators):
                visit(gen.target, comp_scope)
                if idx:
                    visit(gen.iter, comp_scope)
                for cond in gen.ifs:
                    visit(cond, comp_scope)
            if isinstance(node, ast.DictComp):
                visit(node.key, comp_scope)
                visit(node.value, comp_scope)
            else:
                visit(node.elt, comp_scope)
            return
        if isinstance(node, ast.If):
            if id(node) not in tc_ifs:
                visit(node.test, cur_scope)
            for branch in runtime_if_branches(node, tc_ifs):
                for stmt in branch:
                    visit(stmt, cur_scope)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, cur_scope)

    node = function.node
    if isinstance(node, ast.Lambda):
        visit(node.body, fn_scope)
    else:
        for stmt in node.body:
            visit(stmt, fn_scope)
    return frozenset(found), frozenset(nl_writes)


def _is_inside_scope(candidate: Scope, ancestor: Scope) -> bool:
    cur = candidate.parent
    while cur is not None:
        if cur is ancestor:
            return True
        cur = cur.parent
    return False
