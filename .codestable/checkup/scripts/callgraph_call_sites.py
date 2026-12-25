"""调用图 AST 调用点提取与流敏感词法绑定。

以真实 AST 节点身份记录调用点与引用点，避免按 ``(receiver, name, line)`` 合并丢失同行异作用域调用；
统一按 Python LEGB 词法归属、唯一 ``TYPE_CHECKING`` 运行时分支、定义点锚点快照、高阶/惰性回调
精确分类与按真实调用点投递的自由变量可达绑定解析调用与跨模块导出。纯标准库、Py3.8。
"""

from __future__ import annotations

import ast
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import (
    AbstractSet,
    Deque,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from tools.dead_code_usage.source_ast import (
    ParsedSource,
    is_always_true_test,
    resolve_script_sibling_module,
    root_module_heads,
    runtime_if_branches,
)

SCOPE_MODULE = "module"
SCOPE_CLASS = "class"
SCOPE_FUNCTION = "function"
SCOPE_LAMBDA = "lambda"
SCOPE_COMPREHENSION = "comprehension"
_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
_COMPREHENSION_NODES = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
CallableNode = Union[ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda]

INSPECT_BUILTINS = frozenset(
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
SYNC_KEY_BUILTINS = frozenset({"sorted", "min", "max"})
LAZY_ITER_BUILTINS = frozenset({"map", "filter"})
CONSUMER_BUILTINS = frozenset({"list", "tuple", "set", "dict", "sorted", "sum", "any", "all", "next", "min", "max"})
PASSTHROUGH_ITER_BUILTINS = frozenset({"iter", "enumerate", "zip", "reversed"})
_FIRST_ARG_ONLY_CONSUMERS = frozenset({"next", "sum"})
_MAX_LOOP_ITERS = 16


@dataclass(frozen=True)
class BindingAtom:
    """单个可达词法绑定目标。"""

    kind: str  # "func" | "class" | "import_module" | "import_attr" | "lazy_iter" | "unbound" | "value"
    target: str = ""
    attr: str = ""


VALUE_ATOM = BindingAtom("value")
VALUE_SET: FrozenSet[BindingAtom] = frozenset((VALUE_ATOM,))
UNBOUND_ATOM = BindingAtom("unbound")
UNBOUND_SET: FrozenSet[BindingAtom] = frozenset((UNBOUND_ATOM,))
BindingState = Dict[str, FrozenSet[BindingAtom]]
ScopeSnapshot = Dict["LexicalScope", BindingState]
_ExitRecord = Tuple[BindingState, FrozenSet["LexicalScope"]]


@dataclass(frozen=True)
class CalledParamSlots:
    """仓内可调用体实际执行（或转发给被调用形参槽）的形参位置集合。"""

    pos: FrozenSet[int]
    kw: FrozenSet[str]
    vararg: bool = False


@dataclass(frozen=True)
class CallArgActions:
    """单次函数调用中各类实参的语义动作分类。"""

    sync_callbacks: Tuple[ast.expr, ...]
    consumed_iters: Tuple[ast.expr, ...]
    escaped: Tuple[ast.expr, ...]


@dataclass
class _FlowResult:
    """单语句/语句块的流敏感控制流输出（区分正常落出、break、continue、return、raise）。"""

    state: BindingState
    falls: bool
    escaped: FrozenSet[LexicalScope]
    breaks: List[_ExitRecord]
    continues: List[_ExitRecord]
    returns: List[_ExitRecord]
    raises: List[_ExitRecord]


@dataclass
class _ExcAcc:
    """当前 ``try`` 层级的逐语句增量异常状态累加器。"""

    scope: LexicalScope
    state: BindingState
    escaped: FrozenSet[LexicalScope] = frozenset()

    def merge(self, state: BindingState, escaped: FrozenSet[LexicalScope], *, track_unbound: bool) -> None:
        self.state = _merge_states(self.state, state, track_unbound=track_unbound)
        self.escaped = self.escaped | escaped


@dataclass
class _MayRaiseAcc:
    """当前 ``with`` 层级的真实可抛点快照累加器（仅在可能抛异常的操作处合并）。"""

    scope: LexicalScope
    state: Optional[BindingState] = None
    escaped: FrozenSet[LexicalScope] = frozenset()

    def merge(self, state: BindingState, escaped: FrozenSet[LexicalScope], *, track_unbound: bool) -> None:
        if self.state is None:
            self.state = dict(state)
            self.escaped = escaped
            return
        self.state = _merge_states(self.state, state, track_unbound=track_unbound)
        self.escaped = self.escaped | escaped


class LexicalScope:
    """Python LEGB 词法作用域表（模块、类、函数、lambda、推导式）。"""

    __slots__ = (
        "kind",
        "parent",
        "locals",
        "declared_global",
        "declared_nonlocal",
        "final_bindings",
        "_binding_cache",
    )

    def __init__(self, kind: str, parent: Optional[LexicalScope]) -> None:
        self.kind = kind
        self.parent = parent
        self.locals: Set[str] = set()
        self.declared_global: Set[str] = set()
        self.declared_nonlocal: Set[str] = set()
        self.final_bindings: BindingState = {}
        self._binding_cache: Dict[str, Optional[LexicalScope]] = {}

    def module_scope(self) -> LexicalScope:
        scope = self
        while scope.parent is not None:
            scope = scope.parent
        return scope

    def enclosing_callable(self) -> LexicalScope:
        """返回承载当前作用域的最近非推导式作用域。"""
        scope = self
        while scope.kind == SCOPE_COMPREHENSION and scope.parent is not None:
            scope = scope.parent
        return scope

    def ancestors(self) -> Set[LexicalScope]:
        out: Set[LexicalScope] = set()
        cur = self.parent
        while cur is not None:
            out.add(cur)
            cur = cur.parent
        return out

    def binding_scope(self, name: str) -> Optional[LexicalScope]:
        cache = self._binding_cache
        if name in cache:
            return cache[name]
        scope: Optional[LexicalScope] = self
        own = True
        result: Optional[LexicalScope] = None
        while scope is not None:
            if scope.kind == SCOPE_CLASS and not own:
                scope = scope.parent
                continue
            if name in scope.declared_global:
                result = scope.module_scope()
                break
            if name in scope.locals and name not in scope.declared_nonlocal:
                result = scope
                break
            scope = scope.parent
            own = False
        cache[name] = result
        return result


def iter_runtime_stmts(
    stmts: Sequence[ast.stmt],
    tc_ifs: Mapping[int, bool],
) -> Iterator[ast.stmt]:
    """按唯一 ``TYPE_CHECKING`` 运行时分支展开顶层/类体语句块，不进入 ``def``/``class`` 内部。"""
    for stmt in stmts:
        if isinstance(stmt, ast.If):
            for arm in runtime_if_branches(stmt, tc_ifs):
                yield from iter_runtime_stmts(arm, tc_ifs)
            continue
        yield stmt


def collect_class_labels(tree: ast.Module, tc_ifs: Mapping[int, bool]) -> Dict[int, str]:
    """为模块顶层运行时 ``ClassDef`` 分配文件内唯一类标签（单定义保留原名，重名加 ``@lineno``）。"""
    labels: Dict[int, str] = {}
    used: Set[str] = set()
    for node in iter_runtime_stmts(tree.body, tc_ifs):
        if not isinstance(node, ast.ClassDef):
            continue
        label = node.name
        if label in used:
            label = f"{node.name}@{node.lineno}"
            if label in used:
                label = f"{node.name}@{node.lineno}:{node.col_offset}"
        used.add(label)
        labels[id(node)] = label
    return labels


def module_name_from_rel(rel: str) -> str:
    normalized = rel.replace("\\", "/")
    if normalized.endswith("/__init__.py"):
        return normalized[: -len("/__init__.py")].replace("/", ".")
    if normalized.endswith(".py"):
        return normalized[:-3].replace("/", ".")
    return normalized.replace("/", ".")


def relative_import_module(rel: str, level: int, module: str) -> str:
    normalized = rel.replace("\\", "/")
    mod_name = normalized[:-3].replace("/", ".") if normalized.endswith(".py") else normalized.replace("/", ".")
    package_parts = mod_name.split(".")[:-1]
    if level > 1:
        package_parts = package_parts[: -(level - 1)]
    base = ".".join(package_parts)
    return f"{base}.{module}" if base and module else (module or base)


def resolve_import_alias_module(
    rel: str,
    alias_name: str,
    asname: Optional[str],
    indexed_rels: AbstractSet[str],
    root_heads: AbstractSet[str],
) -> str:
    """统一解析 ``import x [as y]`` 目标模块名（含非包脚本目录严格交集兄弟导入）。"""
    sibling = resolve_script_sibling_module(rel, alias_name, indexed_rels, root_heads)
    if sibling is not None:
        return sibling
    return alias_name if asname else alias_name.split(".")[0]


def resolve_import_from_module(
    rel: str,
    level: int,
    module: Optional[str],
    indexed_rels: AbstractSet[str],
    root_heads: AbstractSet[str],
) -> str:
    """统一解析 ``from ... import ...`` 源模块名（含相对导入与非包脚本兄弟导入）。"""
    raw = module or ""
    if level:
        return relative_import_module(rel, int(level), raw)
    sibling = resolve_script_sibling_module(rel, raw, indexed_rels, root_heads)
    return sibling if sibling is not None else raw


def is_unshadowed_builtin(expr: ast.AST, scope: LexicalScope, names: FrozenSet[str]) -> Optional[str]:
    """若 ``expr`` 为当前作用域未被遮蔽的目标内置名，返回该名；否则返回 None。"""
    if isinstance(expr, ast.Name) and expr.id in names and scope.binding_scope(expr.id) is None:
        return expr.id
    return None


def is_two_arg_iter_call(call: ast.Call, scope: LexicalScope) -> bool:
    return (
        is_unshadowed_builtin(call.func, scope, frozenset(("iter",))) == "iter"
        and len(call.args) == 2
        and not call.keywords
        and not any(isinstance(arg, ast.Starred) for arg in call.args)
    )


def is_functools_reduce(callee_atoms: Iterable[BindingAtom]) -> bool:
    return any(
        atom.kind == "import_attr" and atom.target == "functools" and atom.attr == "reduce" for atom in callee_atoms
    )


def classify_call_args(
    call: ast.Call,
    scope: LexicalScope,
    callee_atoms: Iterable[BindingAtom],
    target_quals: Sequence[str],
    called_param_slots: Mapping[str, CalledParamSlots],
    *,
    has_unknown_callee: bool = False,
    pos_offsets: Optional[Mapping[str, int]] = None,
) -> CallArgActions:
    """统一区分纯检查内置、惰性迭代器、同步高阶内置、消费者内置、仓内高阶槽与逃逸实参。"""
    starred_consumed = [arg.value for arg in call.args if isinstance(arg, ast.Starred)]
    pos_args = [(idx, arg) for idx, arg in enumerate(call.args) if not isinstance(arg, ast.Starred)]

    if is_unshadowed_builtin(call.func, scope, INSPECT_BUILTINS) is not None:
        return CallArgActions((), tuple(starred_consumed), ())
    if is_unshadowed_builtin(call.func, scope, LAZY_ITER_BUILTINS) is not None or is_two_arg_iter_call(call, scope):
        return CallArgActions((), tuple(starred_consumed), ())
    if is_unshadowed_builtin(call.func, scope, PASSTHROUGH_ITER_BUILTINS) is not None:
        return CallArgActions((), tuple(starred_consumed), ())

    sync_name = is_unshadowed_builtin(call.func, scope, SYNC_KEY_BUILTINS)
    if sync_name is not None:
        sync_cbs = [kw.value for kw in call.keywords if kw.arg == "key"]
        consumed = starred_consumed + [arg for _idx, arg in pos_args]
        escaped = [kw.value for kw in call.keywords if kw.arg not in ("key", "reverse")]
        return CallArgActions(tuple(sync_cbs), tuple(consumed), tuple(escaped))

    if isinstance(call.func, ast.Attribute) and call.func.attr == "sort":
        sync_cbs = [kw.value for kw in call.keywords if kw.arg == "key"]
        escaped = [arg for _idx, arg in pos_args] + [
            kw.value for kw in call.keywords if kw.arg not in ("key", "reverse")
        ]
        return CallArgActions(tuple(sync_cbs), tuple(starred_consumed), tuple(escaped))

    if is_functools_reduce(callee_atoms):
        sync_cbs = []
        consumed = list(starred_consumed)
        escaped = []
        for idx, arg in pos_args:
            if idx == 0:
                sync_cbs.append(arg)
            elif idx == 1:
                consumed.append(arg)
            else:
                escaped.append(arg)
        for kw in call.keywords:
            if kw.arg == "function":
                sync_cbs.append(kw.value)
            elif kw.arg == "sequence":
                consumed.append(kw.value)
            else:
                escaped.append(kw.value)
        return CallArgActions(tuple(sync_cbs), tuple(consumed), tuple(escaped))

    consumer_name = is_unshadowed_builtin(call.func, scope, CONSUMER_BUILTINS)
    if consumer_name is not None:
        consumed = list(starred_consumed)
        escaped = []
        for idx, arg in pos_args:
            if consumer_name in _FIRST_ARG_ONLY_CONSUMERS and idx > 0:
                escaped.append(arg)
            else:
                consumed.append(arg)
        escaped.extend(kw.value for kw in call.keywords)
        return CallArgActions((), tuple(consumed), tuple(escaped))

    if target_quals and not has_unknown_callee:
        pos_slots: Set[int] = set()
        kw_slots: Set[str] = set()
        any_vararg = False
        for tqual in target_quals:
            slot = called_param_slots.get(tqual)
            if slot is not None:
                offset = pos_offsets.get(tqual, 0) if pos_offsets is not None else 0
                pos_slots.update(p + offset for p in slot.pos)
                kw_slots.update(slot.kw)
                any_vararg = any_vararg or slot.vararg
        sync_cbs = []
        escaped = []
        for idx, arg in pos_args:
            if idx in pos_slots or any_vararg:
                sync_cbs.append(arg)
            else:
                escaped.append(arg)
        for kw in call.keywords:
            if kw.arg is not None and kw.arg in kw_slots:
                sync_cbs.append(kw.value)
            else:
                escaped.append(kw.value)
        return CallArgActions(tuple(sync_cbs), tuple(starred_consumed), tuple(escaped))

    escaped = [arg for _idx, arg in pos_args] + [kw.value for kw in call.keywords]
    return CallArgActions((), tuple(starred_consumed), tuple(escaped))


def _param_names(args: ast.arguments) -> Set[str]:
    names = {arg.arg for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]}
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _scan_scope_ownership(tree: ast.Module) -> Dict[int, LexicalScope]:
    """第一遍：对完整 AST 按 Python 编译期 LEGB 规则建立作用域所有权表，建全全部 ``scopes[id(node)]``。"""
    scopes: Dict[int, LexicalScope] = {}

    def build(node: ast.AST, kind: str, parent: Optional[LexicalScope]) -> LexicalScope:
        scope = LexicalScope(kind, parent)
        scopes[id(node)] = scope
        if isinstance(node, (*_FUNCTION_NODES, ast.Lambda)):
            scope.locals.update(_param_names(node.args))
        if isinstance(node, (ast.Module, ast.ClassDef, *_FUNCTION_NODES)):
            for child in node.body:
                scan(child, scope)
        elif isinstance(node, ast.Lambda):
            scan(node.body, scope)
        elif isinstance(node, _COMPREHENSION_NODES):
            for index, generator in enumerate(node.generators):
                scan(generator.target, scope)
                if index:
                    scan(generator.iter, scope)
                for cond in generator.ifs:
                    scan(cond, scope)
            if isinstance(node, ast.DictComp):
                scan(node.key, scope)
                scan(node.value, scope)
            else:
                scan(node.elt, scope)
        return scope

    def scan_signature(args: ast.arguments, scope: LexicalScope) -> None:
        for default in [*args.defaults, *(val for val in args.kw_defaults if val is not None)]:
            scan(default, scope)
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            if arg.annotation is not None:
                scan(arg.annotation, scope)
        if args.vararg is not None and args.vararg.annotation is not None:
            scan(args.vararg.annotation, scope)
        if args.kwarg is not None and args.kwarg.annotation is not None:
            scan(args.kwarg.annotation, scope)

    def scan(node: ast.AST, scope: LexicalScope) -> None:
        if isinstance(node, _FUNCTION_NODES):
            scope.locals.add(node.name)
            for dec in node.decorator_list:
                scan(dec, scope)
            scan_signature(node.args, scope)
            if node.returns is not None:
                scan(node.returns, scope)
            build(node, SCOPE_FUNCTION, scope)
            return
        if isinstance(node, ast.ClassDef):
            scope.locals.add(node.name)
            for part in [*node.decorator_list, *node.bases, *(kw.value for kw in node.keywords)]:
                scan(part, scope)
            build(node, SCOPE_CLASS, scope)
            return
        if isinstance(node, ast.Lambda):
            scan_signature(node.args, scope)
            build(node, SCOPE_LAMBDA, scope)
            return
        if isinstance(node, _COMPREHENSION_NODES):
            scan(node.generators[0].iter, scope)
            build(node, SCOPE_COMPREHENSION, scope)
            return
        if isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name):
                scope.locals.add(node.target.id)
            else:
                scan(node.target, scope)
            scan(node.annotation, scope)
            if node.value is not None:
                scan(node.value, scope)
            return
        if isinstance(node, ast.Name):
            if not isinstance(node.ctx, ast.Load):
                scope.locals.add(node.id)
            return
        if isinstance(node, ast.NamedExpr):
            owner = scope.enclosing_callable()
            owner.locals.add(node.target.id)
            scan(node.value, scope)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name != "*":
                    scope.locals.add(alias.asname or alias.name.split(".")[0])
            return
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    scope.locals.add(alias.asname or alias.name)
            return
        if isinstance(node, ast.Global):
            scope.declared_global.update(node.names)
            return
        if isinstance(node, ast.Nonlocal):
            scope.declared_nonlocal.update(node.names)
            return
        if isinstance(node, ast.ExceptHandler):
            if node.name:
                scope.locals.add(node.name)
            for child in ast.iter_child_nodes(node):
                scan(child, scope)
            return
        for child in ast.iter_child_nodes(node):
            scan(child, scope)

    build(tree, SCOPE_MODULE, None)
    return scopes


def _merge_states(left: BindingState, right: BindingState, *, track_unbound: bool = False) -> BindingState:
    merged: BindingState = {}
    for key in set(left) | set(right):
        lv = left.get(key)
        rv = right.get(key)
        if lv is not None and rv is not None:
            merged[key] = lv | rv
        else:
            present = lv if lv is not None else (rv or frozenset())
            merged[key] = (present | UNBOUND_SET) if track_unbound else present
    return merged


def _merge_exit_records(records: Sequence[_ExitRecord], *, track_unbound: bool = False) -> _ExitRecord:
    state = dict(records[0][0])
    escaped = records[0][1]
    for extra_state, extra_escaped in records[1:]:
        state = _merge_states(state, extra_state, track_unbound=track_unbound)
        escaped = escaped | extra_escaped
    return state, escaped


def _merge_state_into(dst: BindingState, src: Mapping[str, FrozenSet[BindingAtom]]) -> bool:
    changed = False
    for name, atoms in src.items():
        if not atoms:
            continue
        prev = dst.get(name)
        if prev is None:
            dst[name] = atoms
            changed = True
        else:
            nxt = prev | atoms
            if nxt != prev:
                dst[name] = nxt
                changed = True
    return changed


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


def _resolve_free_var_atoms(
    name: str,
    scope: LexicalScope,
    owner: LexicalScope,
    delivered: Mapping[LexicalScope, ScopeSnapshot],
    escaped_scopes: Set[LexicalScope],
    escape_bindings: Mapping[LexicalScope, ScopeSnapshot],
) -> FrozenSet[BindingAtom]:
    """统一自由变量绑定读取原语（供流敏感分析期与索引查询期共用）。"""
    caller = scope.enclosing_callable()
    deliv_map = delivered.get(caller, {})
    deliv = deliv_map.get(owner, {}).get(name, frozenset())
    if owner.kind == SCOPE_MODULE:
        final = owner.final_bindings.get(name, frozenset())
        return (deliv | final) or VALUE_SET
    if owner in deliv_map and caller not in escaped_scopes:
        return deliv or VALUE_SET
    esc = escape_bindings.get(caller, {}).get(owner, {}).get(name, frozenset())
    if esc:
        return (deliv | esc) or VALUE_SET
    final = owner.final_bindings.get(name, frozenset())
    return (deliv | final) or VALUE_SET


def _resolve_class_fallback_atoms(
    local_atoms: Optional[FrozenSet[BindingAtom]],
    mod_atoms: Optional[FrozenSet[BindingAtom]],
) -> Optional[FrozenSet[BindingAtom]]:
    """按 CPython 类体 ``LOAD_NAME`` 语义合成类局部与模块作用域回退（跳过外层函数作用域）。"""
    if local_atoms is None or local_atoms == UNBOUND_SET:
        return mod_atoms
    if UNBOUND_ATOM not in local_atoms:
        return local_atoms
    bound_local = local_atoms - UNBOUND_SET
    if mod_atoms is None:
        return bound_local | VALUE_SET
    return bound_local | mod_atoms


# --- 全仓高阶函数被调用形参槽预扫 ------------------------------------------------------------------


def _is_static_method_node(node: ast.AST) -> bool:
    if not isinstance(node, _FUNCTION_NODES):
        return False
    return any(receiver_text(dec).split(".")[-1] == "staticmethod" for dec in node.decorator_list)


def _is_class_method_node(node: ast.AST) -> bool:
    if not isinstance(node, _FUNCTION_NODES):
        return False
    return any(receiver_text(dec).split(".")[-1] == "classmethod" for dec in node.decorator_list)


def _callable_param_signature(
    node: CallableNode,
    is_bound_method: bool,
) -> Tuple[Dict[str, int], Set[str], Optional[str]]:
    posonly = [arg.arg for arg in node.args.posonlyargs]
    regular = [arg.arg for arg in node.args.args]
    pos_list = posonly + regular
    if is_bound_method and pos_list and pos_list[0] in ("self", "cls"):
        if posonly:
            posonly = posonly[1:]
        else:
            regular = regular[1:]
        pos_list = pos_list[1:]
    pos_index = {name: idx for idx, name in enumerate(pos_list)}
    kw_names = set(regular) | {arg.arg for arg in node.args.kwonlyargs}
    vararg_name = node.args.vararg.arg if node.args.vararg is not None else None
    return pos_index, kw_names, vararg_name


def _build_static_func_tables(
    parsed_by_rel: Mapping[str, ParsedSource],
    node_to_qual: Mapping[int, str],
    indexed_rels: AbstractSet[str],
    root_heads: AbstractSet[str],
) -> Tuple[
    Dict[Tuple[str, str], str],
    Dict[str, Dict[str, str]],
    Dict[str, Dict[str, str]],
    Dict[str, Dict[str, Tuple[str, str]]],
    Dict[Tuple[str, str], str],
    Dict[str, Dict[str, str]],
]:
    """收集静态顶层函数/类导出与模块导入符号，供高阶形参槽预扫与跨模块解析复用。"""
    mod_func_exports: Dict[Tuple[str, str], str] = {}
    mod_class_exports: Dict[Tuple[str, str], str] = {}
    mod_imports: Dict[str, Dict[str, Tuple[str, str]]] = defaultdict(dict)
    mod_modules: Dict[str, Dict[str, str]] = defaultdict(dict)

    for rel, parsed in parsed_by_rel.items():
        mod_name = module_name_from_rel(rel)
        class_labels = collect_class_labels(parsed.tree, parsed.tc_ifs)
        for stmt in iter_runtime_stmts(parsed.tree.body, parsed.tc_ifs):
            if isinstance(stmt, _FUNCTION_NODES):
                qual = node_to_qual.get(id(stmt))
                if qual:
                    mod_func_exports[(mod_name, stmt.name)] = qual
            elif isinstance(stmt, ast.ClassDef):
                mod_class_exports[(mod_name, stmt.name)] = f"{rel}::{class_labels[id(stmt)]}"
            elif isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    if alias.name != "*":
                        bound = alias.asname or alias.name.split(".")[0]
                        mod_modules[rel][bound] = resolve_import_alias_module(
                            rel, alias.name, alias.asname, indexed_rels, root_heads
                        )
            elif isinstance(stmt, ast.ImportFrom):
                src_mod = resolve_import_from_module(rel, int(stmt.level or 0), stmt.module, indexed_rels, root_heads)
                for alias in stmt.names:
                    if alias.name != "*":
                        mod_imports[rel][alias.asname or alias.name] = (src_mod, alias.name)

    resolved_imports: Dict[str, Dict[str, str]] = defaultdict(dict)
    resolved_classes: Dict[str, Dict[str, str]] = defaultdict(dict)
    for rel, imp_map in mod_imports.items():
        for local_name, (src_mod, attr) in imp_map.items():
            target = mod_func_exports.get((src_mod, attr))
            if target:
                resolved_imports[rel][local_name] = target
            cls_target = mod_class_exports.get((src_mod, attr))
            if cls_target:
                resolved_classes[rel][local_name] = cls_target
    for rel, parsed in parsed_by_rel.items():
        class_labels = collect_class_labels(parsed.tree, parsed.tc_ifs)
        for stmt in iter_runtime_stmts(parsed.tree.body, parsed.tc_ifs):
            if isinstance(stmt, _FUNCTION_NODES):
                qual = node_to_qual.get(id(stmt))
                if qual:
                    resolved_imports[rel][stmt.name] = qual
            elif isinstance(stmt, ast.ClassDef):
                resolved_classes[rel][stmt.name] = f"{rel}::{class_labels[id(stmt)]}"
    return mod_func_exports, resolved_imports, mod_modules, mod_imports, mod_class_exports, resolved_classes


def _collect_nested_callables(
    rel: str,
    parent_node: ast.AST,
    cur_cls: Optional[str],
    tc_ifs: Mapping[int, bool],
    node_to_qual: Mapping[int, str],
    out: List[Tuple[str, str, CallableNode, Optional[str], bool]],
) -> None:
    for sub in walk_runtime_body(parent_node, tc_ifs):
        if isinstance(sub, (*_FUNCTION_NODES, ast.Lambda)):
            sub_qual = node_to_qual.get(id(sub))
            if sub_qual:
                out.append((rel, sub_qual, sub, cur_cls, False))
            _collect_nested_callables(rel, sub, cur_cls, tc_ifs, node_to_qual, out)


def _param_sources_for_expr(
    expr: ast.expr,
    aliases: Mapping[str, Set[str]],
    vararg_name: Optional[str],
) -> Set[str]:
    if isinstance(expr, ast.Name):
        return set(aliases.get(expr.id, ()))
    if isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Name) and expr.value.id == vararg_name:
        return {vararg_name} if vararg_name else set()
    return set()


def _collect_lazy_param_sources(
    expr: ast.expr,
    fscope: LexicalScope,
    aliases: Mapping[str, Set[str]],
    vararg_name: Optional[str],
    lazy_aliases: Mapping[str, Set[str]],
) -> Set[str]:
    """递归穿透惰性迭代器与透传包装（map/filter/2参iter/enumerate/zip/reversed/iter）提取回调形参来源。"""
    if isinstance(expr, ast.Starred):
        return _collect_lazy_param_sources(expr.value, fscope, aliases, vararg_name, lazy_aliases)
    if isinstance(expr, ast.Name):
        return set(lazy_aliases.get(expr.id, ()))
    if isinstance(expr, ast.IfExp):
        return _collect_lazy_param_sources(
            expr.body, fscope, aliases, vararg_name, lazy_aliases
        ) | _collect_lazy_param_sources(expr.orelse, fscope, aliases, vararg_name, lazy_aliases)
    if isinstance(expr, ast.BoolOp):
        out: Set[str] = set()
        for val in expr.values:
            out.update(_collect_lazy_param_sources(val, fscope, aliases, vararg_name, lazy_aliases))
        return out
    if isinstance(expr, ast.Call):
        lazy_name = is_unshadowed_builtin(expr.func, fscope, LAZY_ITER_BUILTINS)
        if lazy_name is not None:
            out = set()
            if expr.args and not isinstance(expr.args[0], ast.Starred):
                cb_expr = expr.args[0]
                if not (lazy_name == "filter" and isinstance(cb_expr, ast.Constant) and cb_expr.value is None):
                    out.update(_param_sources_for_expr(cb_expr, aliases, vararg_name))
            for arg in expr.args[1:]:
                out.update(_collect_lazy_param_sources(arg, fscope, aliases, vararg_name, lazy_aliases))
            return out
        if is_two_arg_iter_call(expr, fscope):
            return _param_sources_for_expr(expr.args[0], aliases, vararg_name)
        pass_name = is_unshadowed_builtin(expr.func, fscope, PASSTHROUGH_ITER_BUILTINS)
        if pass_name is not None:
            out = set()
            for arg in expr.args:
                out.update(_collect_lazy_param_sources(arg, fscope, aliases, vararg_name, lazy_aliases))
            if pass_name == "enumerate":
                for kw in expr.keywords:
                    if kw.arg == "iterable":
                        out.update(_collect_lazy_param_sources(kw.value, fscope, aliases, vararg_name, lazy_aliases))
            return out
    return set()


def _is_prescan_functools_reduce(
    func_expr: ast.expr,
    rel: str,
    fscope: LexicalScope,
    mod_imports: Mapping[str, Mapping[str, Tuple[str, str]]],
    mod_modules: Mapping[str, Mapping[str, str]],
) -> bool:
    if isinstance(func_expr, ast.Name):
        owner = fscope.binding_scope(func_expr.id)
        if owner is not None and owner.kind == SCOPE_MODULE:
            return mod_imports[rel].get(func_expr.id) == ("functools", "reduce")
    elif isinstance(func_expr, ast.Attribute) and func_expr.attr == "reduce" and isinstance(func_expr.value, ast.Name):
        owner = fscope.binding_scope(func_expr.value.id)
        if owner is not None and owner.kind == SCOPE_MODULE:
            return mod_modules[rel].get(func_expr.value.id) == "functools"
    return False


def _resolve_static_callee_for_prescan(
    func_expr: ast.expr,
    rel: str,
    cur_cls: Optional[str],
    fscope: LexicalScope,
    local_nested: Mapping[str, str],
    resolved_imports: Mapping[str, Mapping[str, str]],
    resolved_classes: Mapping[str, Mapping[str, str]],
    class_methods: Mapping[str, Mapping[str, str]],
    unbound_on_class_quals: AbstractSet[str],
    mod_modules: Mapping[str, Mapping[str, str]],
    mod_func_exports: Mapping[Tuple[str, str], str],
    mod_class_exports: Mapping[Tuple[str, str], str],
) -> Tuple[Optional[str], int]:
    if isinstance(func_expr, ast.Name):
        if func_expr.id in local_nested:
            return local_nested[func_expr.id], 0
        owner = fscope.binding_scope(func_expr.id)
        if owner is not None and owner.kind == SCOPE_MODULE:
            return resolved_imports[rel].get(func_expr.id), 0
    elif isinstance(func_expr, ast.Attribute) and isinstance(func_expr.value, ast.Name):
        if cur_cls is not None and func_expr.value.id in ("self", "cls"):
            return class_methods.get(cur_cls, {}).get(func_expr.attr), 0
        owner = fscope.binding_scope(func_expr.value.id)
        if owner is not None and owner.kind == SCOPE_MODULE:
            cls_target = resolved_classes[rel].get(func_expr.value.id)
            if cls_target is not None:
                mqual = class_methods.get(cls_target, {}).get(func_expr.attr)
                if mqual is not None:
                    return mqual, (1 if mqual in unbound_on_class_quals else 0)
            mod_target = mod_modules[rel].get(func_expr.value.id)
            if mod_target:
                return mod_func_exports.get((mod_target, func_expr.attr)), 0
    elif (
        isinstance(func_expr, ast.Attribute)
        and isinstance(func_expr.value, ast.Attribute)
        and isinstance(func_expr.value.value, ast.Name)
    ):
        owner = fscope.binding_scope(func_expr.value.value.id)
        if owner is not None and owner.kind == SCOPE_MODULE:
            mod_target = mod_modules[rel].get(func_expr.value.value.id)
            if mod_target:
                cls_target = mod_class_exports.get((mod_target, func_expr.value.attr))
                if cls_target is not None:
                    mqual = class_methods.get(cls_target, {}).get(func_expr.attr)
                    if mqual is not None:
                        return mqual, (1 if mqual in unbound_on_class_quals else 0)
    return None, 0


def _prescan_called_param_slots(
    parsed_by_rel: Mapping[str, ParsedSource],
    module_scopes: Mapping[str, Dict[int, LexicalScope]],
    node_to_qual: Mapping[int, str],
    indexed_rels: AbstractSet[str],
    root_heads: AbstractSet[str],
) -> Tuple[Dict[str, CalledParamSlots], Dict[Tuple[str, str], str]]:
    """预扫并传播仓内函数实际调用（或转发给被调用形参槽）的形参位置集合。"""
    (
        mod_func_exports,
        resolved_imports,
        mod_modules,
        mod_imports,
        mod_class_exports,
        resolved_classes,
    ) = _build_static_func_tables(parsed_by_rel, node_to_qual, indexed_rels, root_heads)
    class_methods: Dict[str, Dict[str, str]] = defaultdict(dict)
    unbound_on_class_quals: Set[str] = set()
    callables: List[Tuple[str, str, CallableNode, Optional[str], bool]] = []

    for rel, parsed in parsed_by_rel.items():
        class_labels = collect_class_labels(parsed.tree, parsed.tc_ifs)
        for stmt in iter_runtime_stmts(parsed.tree.body, parsed.tc_ifs):
            if isinstance(stmt, ast.ClassDef):
                ckey = f"{rel}::{class_labels[id(stmt)]}"
                for item in iter_runtime_stmts(stmt.body, parsed.tc_ifs):
                    if isinstance(item, _FUNCTION_NODES):
                        qual = node_to_qual.get(id(item))
                        if qual:
                            class_methods[ckey][item.name] = qual
                            if not _is_static_method_node(item) and not _is_class_method_node(item):
                                unbound_on_class_quals.add(qual)

        for stmt in iter_runtime_stmts(parsed.tree.body, parsed.tc_ifs):
            if isinstance(stmt, _FUNCTION_NODES):
                qual = node_to_qual.get(id(stmt))
                if qual:
                    callables.append((rel, qual, stmt, None, False))
                    _collect_nested_callables(rel, stmt, None, parsed.tc_ifs, node_to_qual, callables)
            elif isinstance(stmt, ast.ClassDef):
                ckey = f"{rel}::{class_labels[id(stmt)]}"
                for item in iter_runtime_stmts(stmt.body, parsed.tc_ifs):
                    if isinstance(item, _FUNCTION_NODES):
                        qual = node_to_qual.get(id(item))
                        if qual:
                            is_bound = not _is_static_method_node(item)
                            callables.append((rel, qual, item, ckey, is_bound))
                            _collect_nested_callables(rel, item, ckey, parsed.tc_ifs, node_to_qual, callables)

    signatures: Dict[str, Tuple[Dict[str, int], Set[str], Optional[str]]] = {}
    direct_called: Dict[str, Set[str]] = defaultdict(set)
    # 反向转发图: (callee_qual, slot_key) -> List[(caller_qual, param_name)]
    # slot_key 为 ("pos", int) | ("kw", str) | ("vararg", 0)
    rev_forward: Dict[Tuple[str, Tuple[str, object]], List[Tuple[str, str]]] = defaultdict(list)

    for rel, qual, fnode, cur_cls, is_bound in callables:
        pos_index, kw_names, vararg_name = _callable_param_signature(fnode, is_bound)
        signatures[qual] = (pos_index, kw_names, vararg_name)
        all_params = set(pos_index) | kw_names | ({vararg_name} if vararg_name else set())
        if not all_params:
            continue
        fscope = module_scopes[rel][id(fnode)]
        tc_ifs = parsed_by_rel[rel].tc_ifs
        local_nested: Dict[str, str] = {}
        aliases: Dict[str, Set[str]] = {p: {p} for p in all_params}
        lazy_aliases: Dict[str, Set[str]] = defaultdict(set)
        calls_list: List[ast.Call] = []
        iter_for_targets: Dict[str, Set[str]] = defaultdict(set)
        consumed_iter_exprs: List[ast.expr] = []

        for node in walk_runtime_body(fnode, tc_ifs):
            if isinstance(node, _FUNCTION_NODES):
                nqual = node_to_qual.get(id(node))
                if nqual:
                    local_nested[node.name] = nqual
            elif isinstance(node, ast.Assign):
                if isinstance(node.value, ast.Name) and node.value.id in aliases:
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            aliases.setdefault(tgt.id, set()).update(aliases[node.value.id])
                lazy_srcs = _collect_lazy_param_sources(node.value, fscope, aliases, vararg_name, lazy_aliases)
                if lazy_srcs:
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            lazy_aliases[tgt.id].update(lazy_srcs)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                consumed_iter_exprs.append(node.iter)
                if isinstance(node.iter, ast.Name) and vararg_name and node.iter.id == vararg_name:
                    for tname in _extract_target_names(node.target):
                        iter_for_targets[tname].add(vararg_name)
            elif isinstance(node, _COMPREHENSION_NODES):
                for gen in node.generators:
                    consumed_iter_exprs.append(gen.iter)
            elif isinstance(node, ast.Call):
                calls_list.append(node)

        for tname, srcs in iter_for_targets.items():
            aliases.setdefault(tname, set()).update(srcs)

        for iter_expr in consumed_iter_exprs:
            direct_called[qual].update(
                _collect_lazy_param_sources(iter_expr, fscope, aliases, vararg_name, lazy_aliases)
            )

        for call in calls_list:
            direct_called[qual].update(_param_sources_for_expr(call.func, aliases, vararg_name))
            for arg in call.args:
                if isinstance(arg, ast.Starred):
                    direct_called[qual].update(
                        _collect_lazy_param_sources(arg.value, fscope, aliases, vararg_name, lazy_aliases)
                    )
            if is_unshadowed_builtin(call.func, fscope, SYNC_KEY_BUILTINS) is not None:
                for kw in call.keywords:
                    if kw.arg == "key":
                        direct_called[qual].update(_param_sources_for_expr(kw.value, aliases, vararg_name))
                for arg in call.args:
                    if not isinstance(arg, ast.Starred):
                        direct_called[qual].update(
                            _collect_lazy_param_sources(arg, fscope, aliases, vararg_name, lazy_aliases)
                        )
                continue
            if isinstance(call.func, ast.Attribute) and call.func.attr == "sort":
                for kw in call.keywords:
                    if kw.arg == "key":
                        direct_called[qual].update(_param_sources_for_expr(kw.value, aliases, vararg_name))
                continue
            if _is_prescan_functools_reduce(call.func, rel, fscope, mod_imports, mod_modules):
                pos_args = [(idx, arg) for idx, arg in enumerate(call.args) if not isinstance(arg, ast.Starred)]
                for idx, arg in pos_args:
                    if idx == 0:
                        direct_called[qual].update(_param_sources_for_expr(arg, aliases, vararg_name))
                    elif idx == 1:
                        direct_called[qual].update(
                            _collect_lazy_param_sources(arg, fscope, aliases, vararg_name, lazy_aliases)
                        )
                for kw in call.keywords:
                    if kw.arg == "function":
                        direct_called[qual].update(_param_sources_for_expr(kw.value, aliases, vararg_name))
                    elif kw.arg == "sequence":
                        direct_called[qual].update(
                            _collect_lazy_param_sources(kw.value, fscope, aliases, vararg_name, lazy_aliases)
                        )
                continue
            consumer_name = is_unshadowed_builtin(call.func, fscope, CONSUMER_BUILTINS)
            if consumer_name is not None:
                for idx, arg in enumerate(call.args):
                    if isinstance(arg, ast.Starred):
                        continue
                    if consumer_name in _FIRST_ARG_ONLY_CONSUMERS and idx > 0:
                        continue
                    direct_called[qual].update(
                        _collect_lazy_param_sources(arg, fscope, aliases, vararg_name, lazy_aliases)
                    )
                continue
            callee_qual, pos_offset = _resolve_static_callee_for_prescan(
                call.func,
                rel,
                cur_cls,
                fscope,
                local_nested,
                resolved_imports,
                resolved_classes,
                class_methods,
                unbound_on_class_quals,
                mod_modules,
                mod_func_exports,
                mod_class_exports,
            )
            if callee_qual is None:
                continue
            for idx, arg in enumerate(call.args):
                if isinstance(arg, ast.Starred):
                    for pname in _param_sources_for_expr(arg.value, aliases, vararg_name):
                        rev_forward[(callee_qual, ("vararg", 0))].append((qual, pname))
                    continue
                if idx < pos_offset:
                    continue
                mapped_idx = idx - pos_offset
                for pname in _param_sources_for_expr(arg, aliases, vararg_name):
                    rev_forward[(callee_qual, ("pos", mapped_idx))].append((qual, pname))
                    rev_forward[(callee_qual, ("vararg", 0))].append((qual, pname))
            for kw in call.keywords:
                if kw.arg is not None:
                    for pname in _param_sources_for_expr(kw.value, aliases, vararg_name):
                        rev_forward[(callee_qual, ("kw", kw.arg))].append((qual, pname))

    # 不动点传播被调用形参槽
    called_params: Dict[str, Set[str]] = defaultdict(set)
    queue: Deque[Tuple[str, str]] = deque()
    for qual, pnames in direct_called.items():
        for pname in pnames:
            called_params[qual].add(pname)
            queue.append((qual, pname))

    while queue:
        cur_qual, pname = queue.popleft()
        pos_index, kw_names, vararg_name = signatures[cur_qual]
        slot_keys: List[Tuple[str, object]] = []
        if pname in pos_index:
            slot_keys.append(("pos", pos_index[pname]))
        if pname in kw_names:
            slot_keys.append(("kw", pname))
        if pname == vararg_name:
            slot_keys.append(("vararg", 0))
        for skey in slot_keys:
            for caller_qual, caller_param in rev_forward.get((cur_qual, skey), ()):
                if caller_param not in called_params[caller_qual]:
                    called_params[caller_qual].add(caller_param)
                    queue.append((caller_qual, caller_param))

    result: Dict[str, CalledParamSlots] = {}
    for qual, (pos_index, kw_names, vararg_name) in signatures.items():
        cset = called_params.get(qual)
        if not cset:
            result[qual] = CalledParamSlots(frozenset(), frozenset(), False)
            continue
        pos_hit = frozenset(pos_index[p] for p in cset if p in pos_index)
        kw_hit = frozenset(p for p in cset if p in kw_names)
        result[qual] = CalledParamSlots(pos_hit, kw_hit, vararg_name in cset if vararg_name else False)
    return result, mod_func_exports


class _ScopeFlowAnalyzer:
    """第二遍：按唯一运行时分支、定义点锚点与真实调用点自由变量投递分析单模块词法绑定。"""

    def __init__(
        self,
        rel: str,
        scopes: Dict[int, LexicalScope],
        node_to_qual: Dict[int, str],
        tc_ifs: Mapping[int, bool],
        class_labels: Mapping[int, str],
        called_param_slots: Mapping[str, CalledParamSlots],
        static_func_exports: Mapping[Tuple[str, str], str],
        indexed_rels: AbstractSet[str],
        root_heads: AbstractSet[str],
    ) -> None:
        self.rel = rel
        self.scopes = scopes
        self.node_to_qual = node_to_qual
        self.tc_ifs = tc_ifs
        self.class_labels = class_labels
        self.called_param_slots = called_param_slots
        self.static_func_exports = static_func_exports
        self.indexed_rels = indexed_rels
        self.root_heads = root_heads
        self.qual_to_scope: Dict[str, LexicalScope] = {}
        for node_id, qual in node_to_qual.items():
            if node_id in scopes:
                self.qual_to_scope[qual] = scopes[node_id]

        self.use_bindings: Dict[int, FrozenSet[BindingAtom]] = {}
        self.def_snapshots: Dict[int, ScopeSnapshot] = {}
        self.delivered: Dict[LexicalScope, ScopeSnapshot] = defaultdict(dict)
        self.escaped_scopes: Set[LexicalScope] = set()
        self.escape_bindings: Dict[LexicalScope, ScopeSnapshot] = defaultdict(dict)

        self._sym_calls: Dict[LexicalScope, Set[str]] = defaultdict(set)
        self._attr_calls_on_self: Dict[LexicalScope, Set[str]] = defaultdict(set)
        self._decorator_return_scopes: Dict[LexicalScope, Set[LexicalScope]] = defaultdict(set)
        self._class_methods: Dict[str, Dict[str, Set[LexicalScope]]] = defaultdict(lambda: defaultdict(set))
        self._class_method_quals: Dict[str, Dict[str, Set[str]]] = defaultdict(lambda: defaultdict(set))
        self._class_exit_falsy: Dict[Tuple[str, str], bool] = {}
        self._unbound_on_class_quals: Set[str] = set()
        self._scope_owner_class: Dict[LexicalScope, str] = {}
        self._local_func_scopes_by_parent: Dict[LexicalScope, Dict[str, Set[LexicalScope]]] = defaultdict(
            lambda: defaultdict(set)
        )
        self._pending_calls: List[Tuple[LexicalScope, ScopeSnapshot]] = []
        self._next_layer: List[Tuple[ast.AST, LexicalScope]] = []
        self._exc_acc_stack: List[_ExcAcc] = []
        self._may_raise_stack: List[_MayRaiseAcc] = []

    def _record_exc_point(
        self,
        scope: LexicalScope,
        state: BindingState,
        escaped: FrozenSet[LexicalScope],
    ) -> None:
        if self._exc_acc_stack and self._exc_acc_stack[-1].scope is scope:
            self._exc_acc_stack[-1].merge(state, escaped, track_unbound=(scope.kind == SCOPE_CLASS))

    def _record_may_raise_point(
        self,
        scope: LexicalScope,
        state: BindingState,
        escaped: FrozenSet[LexicalScope],
    ) -> None:
        track_unbound = scope.kind == SCOPE_CLASS
        for acc in self._may_raise_stack:
            if acc.scope is scope:
                acc.merge(state, escaped, track_unbound=track_unbound)

    def _cm_may_suppress(
        self,
        context_expr: ast.expr,
        is_async: bool,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
    ) -> bool:
        if not isinstance(context_expr, ast.Call):
            return True
        callee_atoms = self._eval_rhs(context_expr.func, scope, active)
        if not callee_atoms or any(a.kind != "class" for a in callee_atoms):
            return True
        exit_name = "__aexit__" if is_async else "__exit__"
        for atom in callee_atoms:
            if not self._class_exit_falsy.get((atom.target, exit_name), False):
                return True
        return False

    def analyze_module(self, tree: ast.Module) -> None:
        self._prescan_call_topology(tree)
        mod_scope = self.scopes[id(tree)]
        res = self._transfer_stmts(tree.body, mod_scope, {mod_scope: {}}, frozenset())
        mod_scope.final_bindings = res.state
        self._flush_deliveries()

        layer = self._next_layer
        self._next_layer = []
        while layer:
            for node, scope in layer:
                self._analyze_callable_scope(node, scope)
            self._flush_deliveries()
            layer = self._next_layer
            self._next_layer = []

    def _prescan_call_topology(self, tree: ast.Module) -> None:
        """轻扫所有运行时作用域内的直接符号调用与装饰器返回闭包，支撑多跳自由变量投递。"""
        mod_scope = self.scopes[id(tree)]

        def scan_stmts(stmts: Sequence[ast.stmt], scope: LexicalScope, cur_cls: Optional[str]) -> None:
            for stmt in stmts:
                if isinstance(stmt, ast.If):
                    if id(stmt) in self.tc_ifs:
                        for arm in runtime_if_branches(stmt, self.tc_ifs):
                            scan_stmts(arm, scope, cur_cls)
                    else:
                        scan_expr(stmt.test, scope, cur_cls)
                        scan_stmts(stmt.body, scope, cur_cls)
                        scan_stmts(stmt.orelse, scope, cur_cls)
                    continue
                if isinstance(stmt, _FUNCTION_NODES):
                    fscope = self.scopes[id(stmt)]
                    self._local_func_scopes_by_parent[scope][stmt.name].add(fscope)
                    if cur_cls is not None and scope.kind == SCOPE_CLASS:
                        self._class_methods[cur_cls][stmt.name].add(fscope)
                        mqual = self.node_to_qual.get(id(stmt))
                        if mqual:
                            self._class_method_quals[cur_cls][stmt.name].add(mqual)
                            if not _is_static_method_node(stmt) and not _is_class_method_node(stmt):
                                self._unbound_on_class_quals.add(mqual)
                        if stmt.name in ("__exit__", "__aexit__"):
                            key = (cur_cls, stmt.name)
                            is_falsy = func_always_returns_falsy(stmt, self.tc_ifs)
                            prev = self._class_exit_falsy.get(key)
                            self._class_exit_falsy[key] = is_falsy if prev is None else (prev and is_falsy)
                        self._scope_owner_class[fscope] = cur_cls
                    for dec in stmt.decorator_list:
                        scan_expr(dec, scope, cur_cls)
                        if isinstance(dec, ast.Name):
                            self._sym_calls[scope].add(dec.id)
                    for default in [*stmt.args.defaults, *(v for v in stmt.args.kw_defaults if v is not None)]:
                        scan_expr(default, scope, cur_cls)
                    scan_stmts(stmt.body, fscope, cur_cls)
                    continue
                if isinstance(stmt, ast.ClassDef):
                    cscope = self.scopes[id(stmt)]
                    label = self.class_labels.get(id(stmt))
                    ckey = f"{self.rel}::{label}" if (label is not None and scope.kind == SCOPE_MODULE) else None
                    for dec in stmt.decorator_list:
                        scan_expr(dec, scope, cur_cls)
                        if isinstance(dec, ast.Name):
                            self._sym_calls[scope].add(dec.id)
                    for part in [*stmt.bases, *(kw.value for kw in stmt.keywords)]:
                        scan_expr(part, scope, cur_cls)
                    scan_stmts(stmt.body, cscope, ckey)
                    continue
                if isinstance(stmt, ast.Return):
                    if stmt.value is not None:
                        scan_expr(stmt.value, scope, cur_cls)
                        if isinstance(stmt.value, ast.Name):
                            for ret_sc in self._local_func_scopes_by_parent.get(scope, {}).get(stmt.value.id, ()):
                                self._decorator_return_scopes[scope].add(ret_sc)
                    continue
                if isinstance(stmt, (ast.For, ast.AsyncFor)):
                    scan_expr(stmt.iter, scope, cur_cls)
                    scan_expr(stmt.target, scope, cur_cls)
                    scan_stmts(stmt.body, scope, cur_cls)
                    scan_stmts(stmt.orelse, scope, cur_cls)
                    continue
                if isinstance(stmt, ast.While):
                    scan_expr(stmt.test, scope, cur_cls)
                    scan_stmts(stmt.body, scope, cur_cls)
                    if not is_always_true_test(stmt.test):
                        scan_stmts(stmt.orelse, scope, cur_cls)
                    continue
                if isinstance(stmt, (ast.With, ast.AsyncWith)):
                    for item in stmt.items:
                        scan_expr(item.context_expr, scope, cur_cls)
                        if item.optional_vars is not None:
                            scan_expr(item.optional_vars, scope, cur_cls)
                    scan_stmts(stmt.body, scope, cur_cls)
                    continue
                if isinstance(stmt, ast.Try):
                    scan_stmts(stmt.body, scope, cur_cls)
                    for handler in stmt.handlers:
                        if handler.type is not None:
                            scan_expr(handler.type, scope, cur_cls)
                        scan_stmts(handler.body, scope, cur_cls)
                    scan_stmts(stmt.orelse, scope, cur_cls)
                    scan_stmts(stmt.finalbody, scope, cur_cls)
                    continue
                if isinstance(stmt, ast.AnnAssign):
                    scan_expr(stmt.target, scope, cur_cls)
                    if stmt.value is not None:
                        scan_expr(stmt.value, scope, cur_cls)
                    continue
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, ast.expr):
                        scan_expr(child, scope, cur_cls)

        def scan_expr(node: ast.AST, scope: LexicalScope, cur_cls: Optional[str]) -> None:
            if isinstance(node, ast.Lambda):
                lscope = self.scopes[id(node)]
                for default in [*node.args.defaults, *(v for v in node.args.kw_defaults if v is not None)]:
                    scan_expr(default, scope, cur_cls)
                scan_expr(node.body, lscope, cur_cls)
                return
            if isinstance(node, _COMPREHENSION_NODES):
                scan_expr(node.generators[0].iter, scope, cur_cls)
                comp_scope = self.scopes[id(node)]
                for idx, gen in enumerate(node.generators):
                    if idx:
                        scan_expr(gen.iter, comp_scope, cur_cls)
                    scan_expr(gen.target, comp_scope, cur_cls)
                    for cond in gen.ifs:
                        scan_expr(cond, comp_scope, cur_cls)
                if isinstance(node, ast.DictComp):
                    scan_expr(node.key, comp_scope, cur_cls)
                    scan_expr(node.value, comp_scope, cur_cls)
                else:
                    scan_expr(node.elt, comp_scope, cur_cls)
                return
            if isinstance(node, ast.Call):
                caller = scope.enclosing_callable()
                if isinstance(node.func, ast.Name):
                    self._sym_calls[caller].add(node.func.id)
                elif (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in ("self", "cls")
                ):
                    self._attr_calls_on_self[caller].add(node.func.attr)
            for child in ast.iter_child_nodes(node):
                scan_expr(child, scope, cur_cls)

        scan_stmts(tree.body, mod_scope, None)

    def _snapshot_with_delivered(
        self,
        scope: LexicalScope,
        active: Mapping[LexicalScope, BindingState],
    ) -> ScopeSnapshot:
        """先纳入外层宿主已收到的祖先 delivered 环境，再叠加当前活动帧。"""
        snap: ScopeSnapshot = {}
        caller = scope.enclosing_callable()
        for anc_owner, anc_state in self.delivered.get(caller, {}).items():
            snap[anc_owner] = dict(anc_state)
        for sc, st in active.items():
            snap[sc] = dict(st)
        return snap

    def _enqueue_delivery(self, target_scope: LexicalScope, snap: ScopeSnapshot) -> None:
        self._pending_calls.append((target_scope, snap))

    def _deliver_to_scope(self, target_scope: LexicalScope, snap: Mapping[LexicalScope, BindingState]) -> bool:
        anc = target_scope.ancestors()
        target_map = self.delivered[target_scope]
        changed = False
        for owner, state in snap.items():
            if owner not in anc:
                continue
            if owner not in target_map:
                target_map[owner] = {}
                changed = True
            if _merge_state_into(target_map[owner], state):
                changed = True
        return changed

    def _targets_from_atoms(self, atoms: Iterable[BindingAtom]) -> List[LexicalScope]:
        out: List[LexicalScope] = []
        for atom in atoms:
            if atom.kind == "func":
                sc = self.qual_to_scope.get(atom.target)
                if sc is not None:
                    out.append(sc)
            elif atom.kind == "class":
                out.extend(self._class_methods.get(atom.target, {}).get("__init__", ()))
        return out

    def _lazy_targets_from_atoms(self, atoms: Iterable[BindingAtom]) -> List[LexicalScope]:
        out: List[LexicalScope] = []
        for atom in atoms:
            if atom.kind == "lazy_iter":
                sc = self.qual_to_scope.get(atom.target)
                if sc is not None:
                    out.append(sc)
        return out

    def _escaped_scopes_from_atoms(self, atoms: Iterable[BindingAtom]) -> FrozenSet[LexicalScope]:
        out: Set[LexicalScope] = set()
        for atom in atoms:
            if atom.kind in ("func", "lazy_iter"):
                sc = self.qual_to_scope.get(atom.target)
                if sc is not None and sc.parent is not None and sc.parent.kind not in (SCOPE_MODULE, SCOPE_CLASS):
                    out.add(sc)
        return frozenset(out)

    def _flush_deliveries(self) -> None:
        """沿同模块直接调用链与装饰器返回闭包单调传播自由变量投递至不动点。"""
        queue: Deque[LexicalScope] = deque()
        queued: Set[LexicalScope] = set()
        for target_scope, snap in self._pending_calls:
            if self._deliver_to_scope(target_scope, snap) and target_scope not in queued:
                queue.append(target_scope)
                queued.add(target_scope)
        self._pending_calls.clear()

        while queue:
            cur = queue.popleft()
            queued.discard(cur)
            cur_deliv = self.delivered.get(cur)
            if not cur_deliv:
                continue
            next_targets: Set[LexicalScope] = set()
            for sym in self._sym_calls.get(cur, ()):
                owner = cur.binding_scope(sym)
                if owner is None:
                    continue
                if owner in cur_deliv and sym in cur_deliv[owner]:
                    next_targets.update(self._targets_from_atoms(cur_deliv[owner][sym]))
                elif owner is cur:
                    next_targets.update(self._local_func_scopes_by_parent.get(cur, {}).get(sym, ()))
            cur_cls = self._scope_owner_class.get(cur)
            if cur_cls is not None:
                cls_map = self._class_methods.get(cur_cls, {})
                for mname in self._attr_calls_on_self.get(cur, ()):
                    next_targets.update(cls_map.get(mname, ()))
            for target_scope in next_targets:
                if target_scope is cur:
                    continue
                if self._deliver_to_scope(target_scope, cur_deliv) and target_scope not in queued:
                    queue.append(target_scope)
                    queued.add(target_scope)

    def _publish_exit_escape(
        self,
        scope: LexicalScope,
        exit_state: BindingState,
        escaped: FrozenSet[LexicalScope],
    ) -> None:
        if not escaped:
            return
        snap = self._snapshot_with_delivered(scope, {scope: exit_state})
        for sc in escaped:
            self.escaped_scopes.add(sc)
            anc = sc.ancestors()
            esc_map = self.escape_bindings[sc]
            for owner, state in snap.items():
                if owner in anc:
                    _merge_state_into(esc_map.setdefault(owner, {}), state)

    def _analyze_callable_scope(self, node: ast.AST, scope: LexicalScope) -> None:
        init_state: BindingState = {}
        if isinstance(node, (*_FUNCTION_NODES, ast.Lambda)):
            for pname in _param_names(node.args):
                init_state[pname] = VALUE_SET
        if isinstance(node, ast.Lambda):
            active = {scope: init_state}
            escaped = self._visit_expr(node.body, scope, active)
            escaped = escaped | self._escaped_scopes_from_atoms(self._eval_rhs(node.body, scope, active))
            self._publish_exit_escape(scope, init_state, escaped)
            scope.final_bindings = init_state
        elif isinstance(node, _FUNCTION_NODES):
            res = self._transfer_stmts(node.body, scope, {scope: init_state}, frozenset())
            exits: List[_ExitRecord] = list(res.returns)
            if res.falls:
                exits.append((res.state, res.escaped))
            for exit_state, exit_escaped in exits:
                self._publish_exit_escape(scope, exit_state, exit_escaped)
            if exits:
                merged_final, _ = _merge_exit_records(exits)
                scope.final_bindings = merged_final
            else:
                scope.final_bindings = res.state

    def _lookup_module_fallback(
        self,
        name: str,
        scope: LexicalScope,
        active: Mapping[LexicalScope, BindingState],
    ) -> Optional[FrozenSet[BindingAtom]]:
        mod_scope = scope.module_scope()
        if mod_scope in active:
            if name in active[mod_scope]:
                return active[mod_scope][name]
            if mod_scope.binding_scope(name) is None:
                return None
            return VALUE_SET
        if mod_scope.binding_scope(name) is None:
            return None
        return _resolve_free_var_atoms(
            name, scope, mod_scope, self.delivered, self.escaped_scopes, self.escape_bindings
        )

    def _lookup_name_now(
        self,
        name: str,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
    ) -> Optional[FrozenSet[BindingAtom]]:
        owner = scope.binding_scope(name)
        if owner is None:
            return None
        if owner in active:
            local_atoms = active[owner].get(name)
            if owner.kind == SCOPE_CLASS:
                if local_atoms is not None and UNBOUND_ATOM not in local_atoms:
                    return local_atoms
                mod_atoms = self._lookup_module_fallback(name, scope, active)
                return _resolve_class_fallback_atoms(local_atoms, mod_atoms)
            if local_atoms is not None:
                return local_atoms
            return VALUE_SET
        if scope in active and name in active[scope]:
            return active[scope][name]
        return _resolve_free_var_atoms(name, scope, owner, self.delivered, self.escaped_scopes, self.escape_bindings)

    def _record_load(
        self,
        node: ast.Name,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
    ) -> None:
        owner = scope.binding_scope(node.id)
        if owner is None:
            return
        if owner in active:
            atoms = self._lookup_name_now(node.id, scope, active)
            if atoms is not None:
                prev = self.use_bindings.get(id(node))
                self.use_bindings[id(node)] = atoms if prev is None else (prev | atoms)
        elif scope in active and node.id in active[scope]:
            atoms = active[scope][node.id]
            prev = self.use_bindings.get(id(node))
            self.use_bindings[id(node)] = atoms if prev is None else (prev | atoms)

    def _lazy_atoms_from_call(
        self,
        expr: ast.Call,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
    ) -> Optional[FrozenSet[BindingAtom]]:
        lazy_name = is_unshadowed_builtin(expr.func, scope, LAZY_ITER_BUILTINS)
        if lazy_name is not None:
            out: Set[BindingAtom] = set()
            if expr.args and not isinstance(expr.args[0], ast.Starred):
                cb_expr = expr.args[0]
                if not (lazy_name == "filter" and isinstance(cb_expr, ast.Constant) and cb_expr.value is None):
                    for atom in self._eval_rhs(cb_expr, scope, active):
                        if atom.kind == "func":
                            out.add(BindingAtom("lazy_iter", atom.target))
            for arg in expr.args[1:]:
                if not isinstance(arg, ast.Starred):
                    out.update(a for a in self._eval_rhs(arg, scope, active) if a.kind == "lazy_iter")
            return frozenset(out) if out else VALUE_SET
        if is_two_arg_iter_call(expr, scope):
            out = {
                BindingAtom("lazy_iter", atom.target)
                for atom in self._eval_rhs(expr.args[0], scope, active)
                if atom.kind == "func"
            }
            return frozenset(out) if out else VALUE_SET
        pass_name = is_unshadowed_builtin(expr.func, scope, PASSTHROUGH_ITER_BUILTINS)
        if pass_name is not None:
            out = set()
            for arg in expr.args:
                if not isinstance(arg, ast.Starred):
                    out.update(a for a in self._eval_rhs(arg, scope, active) if a.kind == "lazy_iter")
            if pass_name == "enumerate":
                for kw in expr.keywords:
                    if kw.arg == "iterable":
                        out.update(a for a in self._eval_rhs(kw.value, scope, active) if a.kind == "lazy_iter")
            return frozenset(out) if out else VALUE_SET
        return None

    def _eval_rhs(
        self,
        expr: ast.expr,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
    ) -> FrozenSet[BindingAtom]:
        if isinstance(expr, ast.Name):
            atoms = self._lookup_name_now(expr.id, scope, active)
            return atoms if atoms is not None else VALUE_SET
        if isinstance(expr, ast.Attribute):
            base = self._eval_rhs(expr.value, scope, active)
            out: Set[BindingAtom] = set()
            for atom in base:
                if atom.kind == "import_module":
                    out.add(BindingAtom("import_attr", atom.target, expr.attr))
                elif atom.kind == "import_attr":
                    out.add(BindingAtom("import_attr", f"{atom.target}.{atom.attr}", expr.attr))
                else:
                    out.add(VALUE_ATOM)
            return frozenset(out) if out else VALUE_SET
        if isinstance(expr, ast.Lambda):
            qual = self.node_to_qual.get(id(expr))
            if qual:
                return frozenset((BindingAtom("func", qual),))
            return VALUE_SET
        if isinstance(expr, ast.IfExp):
            return self._eval_rhs(expr.body, scope, active) | self._eval_rhs(expr.orelse, scope, active)
        if isinstance(expr, ast.BoolOp):
            out = set()
            for val in expr.values:
                out.update(self._eval_rhs(val, scope, active))
            return frozenset(out) if out else VALUE_SET
        if isinstance(expr, ast.Subscript):
            base_expr = expr.value
            while isinstance(base_expr, ast.Subscript):
                base_expr = base_expr.value
            base_atoms = self._eval_rhs(base_expr, scope, active)
            cls_atoms = frozenset(a for a in base_atoms if a.kind == "class")
            return cls_atoms if cls_atoms else VALUE_SET
        if isinstance(expr, ast.Call):
            lazy_atoms = self._lazy_atoms_from_call(expr, scope, active)
            if lazy_atoms is not None:
                return lazy_atoms
        return VALUE_SET

    def _bind_name(
        self,
        name: str,
        atoms: FrozenSet[BindingAtom],
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
        *,
        weak: bool = False,
    ) -> None:
        owner = scope.binding_scope(name)
        if owner is None:
            return
        target_scope = owner if owner in active else (scope if scope in active else None)
        if target_scope is None:
            return
        if weak and name in active[target_scope]:
            active[target_scope][name] = active[target_scope][name] | atoms
        else:
            active[target_scope][name] = atoms

    def _resolve_call_targets_for_delivery(
        self,
        call: ast.Call,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
    ) -> Tuple[Set[LexicalScope], List[str], FrozenSet[BindingAtom], bool, Dict[str, int]]:
        """解析调用目标作用域与静态 qual，供高阶形参槽分类与直接调用投递共用。"""
        targets: Set[LexicalScope] = set()
        target_quals: List[str] = []
        callee_atoms: FrozenSet[BindingAtom] = frozenset()
        has_unknown = False
        pos_offsets: Dict[str, int] = {}

        if isinstance(call.func, ast.Name):
            atoms = self._lookup_name_now(call.func.id, scope, active)
            if atoms:
                callee_atoms = atoms
                targets.update(self._targets_from_atoms(atoms))
                for atom in atoms:
                    if atom.kind == "func":
                        target_quals.append(atom.target)
                    elif atom.kind == "import_attr":
                        mapped = self.static_func_exports.get((atom.target, atom.attr))
                        if mapped:
                            target_quals.append(mapped)
                        else:
                            has_unknown = True
                    elif atom.kind == "class":
                        init_quals = self._class_method_quals.get(atom.target, {}).get("__init__", set())
                        if init_quals:
                            target_quals.extend(init_quals)
                        else:
                            has_unknown = True
                    else:
                        has_unknown = True
            else:
                has_unknown = True
        elif isinstance(call.func, ast.Attribute):
            if isinstance(call.func.value, ast.Name) and call.func.value.id in ("self", "cls"):
                cur_cls = self._scope_owner_class.get(scope.enclosing_callable())
                if cur_cls is not None:
                    targets.update(self._class_methods.get(cur_cls, {}).get(call.func.attr, ()))
                    mquals = self._class_method_quals.get(cur_cls, {}).get(call.func.attr, set())
                    target_quals.extend(mquals)
                    if not mquals:
                        has_unknown = True
                else:
                    has_unknown = True
            else:
                base_atoms = self._eval_rhs(call.func.value, scope, active)
                attr_atoms: Set[BindingAtom] = set()
                for atom in base_atoms:
                    if atom.kind == "class":
                        targets.update(self._class_methods.get(atom.target, {}).get(call.func.attr, ()))
                        mquals = self._class_method_quals.get(atom.target, {}).get(call.func.attr, set())
                        target_quals.extend(mquals)
                        for mqual in mquals:
                            if mqual in self._unbound_on_class_quals:
                                pos_offsets[mqual] = 1
                        if not mquals:
                            has_unknown = True
                    elif atom.kind == "import_module":
                        imp = BindingAtom("import_attr", atom.target, call.func.attr)
                        attr_atoms.add(imp)
                        mapped = self.static_func_exports.get((atom.target, call.func.attr))
                        if mapped:
                            target_quals.append(mapped)
                        else:
                            has_unknown = True
                    else:
                        has_unknown = True
                callee_atoms = frozenset(attr_atoms)
        else:
            has_unknown = True
        return targets, target_quals, callee_atoms, has_unknown, pos_offsets

    def _deliver_for_call_expr(
        self,
        call: ast.Call,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
    ) -> FrozenSet[LexicalScope]:
        targets, target_quals, callee_atoms, has_unknown, pos_offsets = self._resolve_call_targets_for_delivery(
            call, scope, active
        )
        actions = classify_call_args(
            call,
            scope,
            callee_atoms,
            target_quals,
            self.called_param_slots,
            has_unknown_callee=has_unknown,
            pos_offsets=pos_offsets,
        )
        callback_targets: Set[LexicalScope] = set()
        for expr in actions.sync_callbacks:
            arg_atoms = self._eval_rhs(expr, scope, active)
            callback_targets.update(self._targets_from_atoms(arg_atoms))
        for expr in actions.consumed_iters:
            iter_atoms = self._eval_rhs(expr, scope, active)
            callback_targets.update(self._lazy_targets_from_atoms(iter_atoms))
        escaped: Set[LexicalScope] = set()
        for expr in actions.escaped:
            escaped.update(self._escaped_scopes_from_atoms(self._eval_rhs(expr, scope, active)))

        all_targets = targets | callback_targets
        if all_targets:
            snap = self._snapshot_with_delivered(scope, active)
            for target_scope in all_targets:
                self._enqueue_delivery(target_scope, snap)
        return frozenset(escaped)

    def _deliver_consumed_iter(
        self,
        expr: ast.expr,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
    ) -> None:
        lazy_targets = self._lazy_targets_from_atoms(self._eval_rhs(expr, scope, active))
        if not lazy_targets:
            return
        snap = self._snapshot_with_delivered(scope, active)
        for target_scope in lazy_targets:
            self._enqueue_delivery(target_scope, snap)

    def _deliver_for_decorator(
        self,
        dec: ast.expr,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
    ) -> None:
        targets: Set[LexicalScope] = set()
        if isinstance(dec, ast.Name):
            atoms = self._lookup_name_now(dec.id, scope, active)
            if atoms:
                targets.update(self._targets_from_atoms(atoms))
        elif isinstance(dec, ast.Attribute):
            base_atoms = self._eval_rhs(dec.value, scope, active)
            for atom in base_atoms:
                if atom.kind == "class":
                    targets.update(self._class_methods.get(atom.target, {}).get(dec.attr, ()))
        elif isinstance(dec, ast.Call):
            if isinstance(dec.func, ast.Name):
                atoms = self._lookup_name_now(dec.func.id, scope, active)
                if atoms:
                    for factory_sc in self._targets_from_atoms(atoms):
                        targets.update(self._decorator_return_scopes.get(factory_sc, ()))
        if not targets:
            return
        snap = self._snapshot_with_delivered(scope, active)
        for target_scope in targets:
            self._enqueue_delivery(target_scope, snap)

    def _visit_target_loads(
        self,
        target: ast.AST,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
    ) -> FrozenSet[LexicalScope]:
        if isinstance(target, ast.Name):
            return frozenset()
        if isinstance(target, ast.Attribute):
            return self._visit_expr(target.value, scope, active)
        if isinstance(target, ast.Subscript):
            return self._visit_expr(target.value, scope, active) | self._visit_expr(target.slice, scope, active)
        if isinstance(target, (ast.Tuple, ast.List)):
            esc: Set[LexicalScope] = set()
            for elt in target.elts:
                esc.update(self._visit_target_loads(elt, scope, active))
            return frozenset(esc)
        if isinstance(target, ast.Starred):
            return self._visit_target_loads(target.value, scope, active)
        return frozenset()

    def _visit_expr(
        self,
        node: ast.AST,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
    ) -> FrozenSet[LexicalScope]:
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                self._record_load(node, scope, active)
            return frozenset()
        if isinstance(node, ast.Lambda):
            self.def_snapshots[id(node)] = self._snapshot_with_delivered(scope, active)
            esc: Set[LexicalScope] = set()
            for default in [*node.args.defaults, *(v for v in node.args.kw_defaults if v is not None)]:
                esc.update(self._visit_expr(default, scope, active))
            lscope = self.scopes[id(node)]
            self._next_layer.append((node, lscope))
            return frozenset(esc)
        if isinstance(node, _COMPREHENSION_NODES):
            esc = set(self._visit_expr(node.generators[0].iter, scope, active))
            self._deliver_consumed_iter(node.generators[0].iter, scope, active)
            comp_scope = self.scopes[id(node)]
            comp_active = dict(active)
            comp_active[comp_scope] = {}
            for index, generator in enumerate(node.generators):
                if index:
                    esc.update(self._visit_expr(generator.iter, comp_scope, comp_active))
                    self._deliver_consumed_iter(generator.iter, comp_scope, comp_active)
                esc.update(self._visit_target_loads(generator.target, comp_scope, comp_active))
                for tname in _extract_target_names(generator.target):
                    self._bind_name(tname, VALUE_SET, comp_scope, comp_active)
                for cond in generator.ifs:
                    esc.update(self._visit_expr(cond, comp_scope, comp_active))
            if isinstance(node, ast.DictComp):
                esc.update(self._visit_expr(node.key, comp_scope, comp_active))
                esc.update(self._visit_expr(node.value, comp_scope, comp_active))
            else:
                esc.update(self._visit_expr(node.elt, comp_scope, comp_active))
            return frozenset(esc)
        if isinstance(node, ast.NamedExpr):
            if expr_may_raise(node.value):
                self._record_may_raise_point(scope, active[scope], frozenset())
            esc = set(self._visit_expr(node.value, scope, active))
            rhs = self._eval_rhs(node.value, scope, active)
            self._bind_name(node.target.id, rhs, scope, active, weak=(scope.kind == SCOPE_COMPREHENSION))
            self._record_exc_point(scope, active[scope], frozenset(esc))
            return frozenset(esc)
        if isinstance(node, ast.IfExp):
            esc = set(self._visit_expr(node.test, scope, active))
            pre = dict(active[scope])
            left_active = dict(active)
            left_active[scope] = dict(pre)
            esc.update(self._visit_expr(node.body, scope, left_active))
            right_active = dict(active)
            right_active[scope] = dict(pre)
            esc.update(self._visit_expr(node.orelse, scope, right_active))
            active[scope] = _merge_states(
                left_active[scope], right_active[scope], track_unbound=(scope.kind == SCOPE_CLASS)
            )
            return frozenset(esc)
        if isinstance(node, ast.BoolOp):
            esc = set(self._visit_expr(node.values[0], scope, active))
            merged = dict(active[scope])
            cur_active = dict(active)
            cur_active[scope] = dict(merged)
            for val in node.values[1:]:
                esc.update(self._visit_expr(val, scope, cur_active))
                merged = _merge_states(merged, cur_active[scope], track_unbound=(scope.kind == SCOPE_CLASS))
            active[scope] = merged
            return frozenset(esc)
        if isinstance(node, ast.Call):
            esc = set(self._visit_expr(node.func, scope, active))
            for arg in node.args:
                esc.update(self._visit_expr(arg, scope, active))
            for kw in node.keywords:
                esc.update(self._visit_expr(kw.value, scope, active))
            esc.update(self._deliver_for_call_expr(node, scope, active))
            return frozenset(esc)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            esc = set()
            for elt in node.elts:
                if isinstance(elt, ast.Starred):
                    esc.update(self._visit_expr(elt.value, scope, active))
                    self._deliver_consumed_iter(elt.value, scope, active)
                else:
                    esc.update(self._visit_expr(elt, scope, active))
                    esc.update(self._escaped_scopes_from_atoms(self._eval_rhs(elt, scope, active)))
            return frozenset(esc)
        if isinstance(node, ast.Dict):
            esc = set()
            for key in node.keys:
                if key is not None:
                    esc.update(self._visit_expr(key, scope, active))
            for val in node.values:
                esc.update(self._visit_expr(val, scope, active))
                esc.update(self._escaped_scopes_from_atoms(self._eval_rhs(val, scope, active)))
            return frozenset(esc)
        esc = set()
        for child in ast.iter_child_nodes(node):
            esc.update(self._visit_expr(child, scope, active))
        return frozenset(esc)

    def _transfer_stmts(
        self,
        stmts: Sequence[ast.stmt],
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
        escaped: FrozenSet[LexicalScope],
    ) -> _FlowResult:
        state = dict(active[scope])
        cur_active = dict(active)
        cur_active[scope] = state
        cur_escaped = escaped
        breaks: List[_ExitRecord] = []
        continues: List[_ExitRecord] = []
        returns: List[_ExitRecord] = []
        raises: List[_ExitRecord] = []
        for stmt in stmts:
            self._record_exc_point(scope, state, cur_escaped)
            res = self._transfer_stmt(stmt, scope, cur_active, cur_escaped)
            breaks.extend(res.breaks)
            continues.extend(res.continues)
            returns.extend(res.returns)
            raises.extend(res.raises)
            for r_state, r_escaped in res.raises:
                self._record_exc_point(scope, r_state, r_escaped)
            cur_active[scope] = res.state
            state = res.state
            cur_escaped = res.escaped
            self._record_exc_point(scope, state, cur_escaped)
            if not res.falls:
                return _FlowResult(state, False, cur_escaped, breaks, continues, returns, raises)
        return _FlowResult(state, True, cur_escaped, breaks, continues, returns, raises)

    def _ok(self, state: BindingState, escaped: FrozenSet[LexicalScope]) -> _FlowResult:
        return _FlowResult(state, True, escaped, [], [], [], [])

    def _transfer_stmt(
        self,
        stmt: ast.stmt,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
        escaped: FrozenSet[LexicalScope],
    ) -> _FlowResult:
        state = active[scope]
        if isinstance(stmt, ast.Assign):
            if expr_may_raise(stmt.value):
                self._record_may_raise_point(scope, active[scope], escaped)
            escaped = escaped | self._visit_expr(stmt.value, scope, active)
            rhs = self._eval_rhs(stmt.value, scope, active)
            rhs_elts: Optional[List[FrozenSet[BindingAtom]]] = None
            if isinstance(stmt.value, (ast.Tuple, ast.List)) and not any(
                isinstance(e, ast.Starred) for e in stmt.value.elts
            ):
                rhs_elts = [self._eval_rhs(e, scope, active) for e in stmt.value.elts]
            for target in stmt.targets:
                if assign_target_may_raise(target, stmt.value):
                    self._record_may_raise_point(scope, active[scope], escaped)
                escaped = escaped | self._visit_target_loads(target, scope, active)
                if isinstance(target, ast.Name):
                    self._bind_name(target.id, rhs, scope, active)
                elif (
                    rhs_elts is not None
                    and isinstance(target, (ast.Tuple, ast.List))
                    and len(target.elts) == len(rhs_elts)
                    and all(isinstance(te, ast.Name) for te in target.elts)
                ):
                    for te, ev in zip(target.elts, rhs_elts):
                        assert isinstance(te, ast.Name)
                        self._bind_name(te.id, ev, scope, active)
                else:
                    if isinstance(target, (ast.Tuple, ast.List)):
                        self._deliver_consumed_iter(stmt.value, scope, active)
                    escaped = escaped | self._escaped_scopes_from_atoms(rhs)
                    for tname in _extract_target_names(target):
                        self._bind_name(tname, VALUE_SET, scope, active)
            return self._ok(active[scope], escaped)
        if isinstance(stmt, ast.AnnAssign):
            if target_bind_may_raise(stmt.target) or (stmt.value is not None and expr_may_raise(stmt.value)):
                self._record_may_raise_point(scope, active[scope], escaped)
            escaped = escaped | self._visit_target_loads(stmt.target, scope, active)
            if stmt.value is not None:
                escaped = escaped | self._visit_expr(stmt.value, scope, active)
                rhs = self._eval_rhs(stmt.value, scope, active)
                if isinstance(stmt.target, ast.Name):
                    self._bind_name(stmt.target.id, rhs, scope, active)
                else:
                    escaped = escaped | self._escaped_scopes_from_atoms(rhs)
            return self._ok(active[scope], escaped)
        if isinstance(stmt, ast.AugAssign):
            self._record_may_raise_point(scope, active[scope], escaped)
            if isinstance(stmt.target, ast.Name):
                self._record_load(stmt.target, scope, active)
            else:
                escaped = escaped | self._visit_target_loads(stmt.target, scope, active)
            escaped = escaped | self._visit_expr(stmt.value, scope, active)
            if isinstance(stmt.target, ast.Name):
                self._bind_name(stmt.target.id, VALUE_SET, scope, active)
            return self._ok(active[scope], escaped)
        if isinstance(stmt, ast.Delete):
            self._record_may_raise_point(scope, active[scope], escaped)
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    del_atoms = UNBOUND_SET if scope.kind == SCOPE_CLASS else VALUE_SET
                    self._bind_name(target.id, del_atoms, scope, active)
                else:
                    escaped = escaped | self._visit_target_loads(target, scope, active)
            return self._ok(active[scope], escaped)
        if isinstance(stmt, ast.Import):
            self._record_may_raise_point(scope, active[scope], escaped)
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name.split(".")[0]
                mod = resolve_import_alias_module(
                    self.rel, alias.name, alias.asname, self.indexed_rels, self.root_heads
                )
                self._bind_name(bound, frozenset((BindingAtom("import_module", mod),)), scope, active)
            return self._ok(active[scope], escaped)
        if isinstance(stmt, ast.ImportFrom):
            self._record_may_raise_point(scope, active[scope], escaped)
            mod = resolve_import_from_module(
                self.rel, int(stmt.level or 0), stmt.module, self.indexed_rels, self.root_heads
            )
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                self._bind_name(bound, frozenset((BindingAtom("import_attr", mod, alias.name),)), scope, active)
            return self._ok(active[scope], escaped)
        if isinstance(stmt, _FUNCTION_NODES):
            self.def_snapshots[id(stmt)] = self._snapshot_with_delivered(scope, active)
            defaults = [*stmt.args.defaults, *(v for v in stmt.args.kw_defaults if v is not None)]
            if stmt.decorator_list or any(expr_may_raise(d) for d in defaults):
                self._record_may_raise_point(scope, active[scope], escaped)
            for dec in stmt.decorator_list:
                escaped = escaped | self._visit_expr(dec, scope, active)
            for default in defaults:
                escaped = escaped | self._visit_expr(default, scope, active)
            fscope = self.scopes[id(stmt)]
            qual = self.node_to_qual.get(id(stmt))
            atom = frozenset((BindingAtom("func", qual),)) if qual else VALUE_SET
            self._bind_name(stmt.name, atom, scope, active)
            for dec in stmt.decorator_list:
                self._deliver_for_decorator(dec, scope, active)
                escaped = escaped | self._escaped_scopes_from_atoms(atom)
            self._next_layer.append((stmt, fscope))
            return self._ok(active[scope], escaped)
        if isinstance(stmt, ast.ClassDef):
            self.def_snapshots[id(stmt)] = self._snapshot_with_delivered(scope, active)
            self._record_may_raise_point(scope, active[scope], escaped)
            for part in [*stmt.decorator_list, *stmt.bases, *(kw.value for kw in stmt.keywords)]:
                escaped = escaped | self._visit_expr(part, scope, active)
            cscope = self.scopes[id(stmt)]
            cls_active = dict(active)
            cls_active[cscope] = {}
            cls_res = self._transfer_stmts(stmt.body, cscope, cls_active, frozenset())
            cscope.final_bindings = cls_res.state
            label = self.class_labels.get(id(stmt))
            atom = (
                frozenset((BindingAtom("class", f"{self.rel}::{label}"),))
                if (label is not None and scope.kind == SCOPE_MODULE)
                else VALUE_SET
            )
            self._bind_name(stmt.name, atom, scope, active)
            for dec in stmt.decorator_list:
                self._deliver_for_decorator(dec, scope, active)
            return self._ok(active[scope], escaped)
        if isinstance(stmt, ast.If):
            return self._transfer_if(stmt, scope, active, escaped)
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            return self._transfer_for(stmt, scope, active, escaped)
        if isinstance(stmt, ast.While):
            return self._transfer_while(stmt, scope, active, escaped)
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            return self._transfer_with(stmt, scope, active, escaped)
        if isinstance(stmt, ast.Try):
            return self._transfer_try(stmt, scope, active, escaped)
        if isinstance(stmt, ast.Break):
            return _FlowResult(state, False, escaped, [(dict(state), escaped)], [], [], [])
        if isinstance(stmt, ast.Continue):
            return _FlowResult(state, False, escaped, [], [(dict(state), escaped)], [], [])
        if isinstance(stmt, ast.Return):
            ret_escaped = escaped
            if stmt.value is not None:
                ret_raises = expr_may_raise(stmt.value)
                if ret_raises:
                    self._record_may_raise_point(scope, active[scope], ret_escaped)
                ret_escaped = ret_escaped | self._visit_expr(stmt.value, scope, active)
                if ret_raises:
                    self._record_may_raise_point(scope, active[scope], ret_escaped)
                ret_escaped = ret_escaped | self._escaped_scopes_from_atoms(self._eval_rhs(stmt.value, scope, active))
            return _FlowResult(active[scope], False, ret_escaped, [], [], [(dict(active[scope]), ret_escaped)], [])
        if isinstance(stmt, ast.Raise):
            self._record_may_raise_point(scope, active[scope], escaped)
            for child in ast.iter_child_nodes(stmt):
                escaped = escaped | self._visit_expr(child, scope, active)
            self._record_may_raise_point(scope, active[scope], escaped)
            return _FlowResult(active[scope], False, escaped, [], [], [], [(dict(active[scope]), escaped)])
        if isinstance(stmt, ast.Expr):
            if expr_may_raise(stmt.value):
                self._record_may_raise_point(scope, active[scope], escaped)
            escaped = escaped | self._visit_expr(stmt.value, scope, active)
            return self._ok(active[scope], escaped)
        if not isinstance(stmt, (ast.Global, ast.Nonlocal, ast.Pass)):
            self._record_may_raise_point(scope, active[scope], escaped)
            for child in ast.iter_child_nodes(stmt):
                escaped = escaped | self._visit_expr(child, scope, active)
        return self._ok(active[scope], escaped)

    def _transfer_if(
        self,
        stmt: ast.If,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
        escaped: FrozenSet[LexicalScope],
    ) -> _FlowResult:
        if id(stmt) in self.tc_ifs:
            (run_arm,) = runtime_if_branches(stmt, self.tc_ifs)
            return self._transfer_stmts(run_arm, scope, active, escaped)
        if expr_may_raise(stmt.test):
            self._record_may_raise_point(scope, active[scope], escaped)
        escaped = escaped | self._visit_expr(stmt.test, scope, active)
        body_res = self._transfer_stmts(stmt.body, scope, active, escaped)
        else_res = self._transfer_stmts(stmt.orelse, scope, active, escaped)
        breaks = body_res.breaks + else_res.breaks
        continues = body_res.continues + else_res.continues
        returns = body_res.returns + else_res.returns
        raises = body_res.raises + else_res.raises
        track_unbound = scope.kind == SCOPE_CLASS
        if body_res.falls and else_res.falls:
            state = _merge_states(body_res.state, else_res.state, track_unbound=track_unbound)
            return _FlowResult(state, True, body_res.escaped | else_res.escaped, breaks, continues, returns, raises)
        if body_res.falls:
            return _FlowResult(body_res.state, True, body_res.escaped, breaks, continues, returns, raises)
        if else_res.falls:
            return _FlowResult(else_res.state, True, else_res.escaped, breaks, continues, returns, raises)
        state = _merge_states(body_res.state, else_res.state, track_unbound=track_unbound)
        return _FlowResult(state, False, body_res.escaped | else_res.escaped, breaks, continues, returns, raises)

    def _transfer_for(
        self,
        stmt: ast.AST,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
        escaped: FrozenSet[LexicalScope],
    ) -> _FlowResult:
        assert isinstance(stmt, (ast.For, ast.AsyncFor))
        self._record_may_raise_point(scope, active[scope], escaped)
        escaped = escaped | self._visit_expr(stmt.iter, scope, active)
        lazy_targets = self._lazy_targets_from_atoms(self._eval_rhs(stmt.iter, scope, active))
        cur = dict(active[scope])
        cur_escaped = escaped
        track_unbound = scope.kind == SCOPE_CLASS
        all_breaks: List[_ExitRecord] = []
        all_returns: List[_ExitRecord] = []
        all_raises: List[_ExitRecord] = []

        for _ in range(_MAX_LOOP_ITERS):
            iter_active = dict(active)
            iter_active[scope] = dict(cur)
            self._record_may_raise_point(scope, iter_active[scope], cur_escaped)
            if lazy_targets:
                snap = self._snapshot_with_delivered(scope, iter_active)
                for target_scope in lazy_targets:
                    self._enqueue_delivery(target_scope, snap)
            iter_esc = cur_escaped | self._visit_target_loads(stmt.target, scope, iter_active)
            for tname in _extract_target_names(stmt.target):
                self._bind_name(tname, VALUE_SET, scope, iter_active)
            body_res = self._transfer_stmts(stmt.body, scope, iter_active, iter_esc)
            all_breaks = body_res.breaks
            all_returns = body_res.returns
            all_raises = body_res.raises
            backedges: List[_ExitRecord] = list(body_res.continues)
            if body_res.falls:
                backedges.append((body_res.state, body_res.escaped))
            if not backedges:
                break
            nxt_state, nxt_escaped = _merge_exit_records([(cur, cur_escaped), *backedges], track_unbound=track_unbound)
            if nxt_state == cur and nxt_escaped == cur_escaped:
                break
            cur, cur_escaped = nxt_state, nxt_escaped

        out_breaks: List[_ExitRecord] = []
        out_continues: List[_ExitRecord] = []
        exits: List[_ExitRecord] = list(all_breaks)
        if stmt.orelse:
            else_active = dict(active)
            else_active[scope] = dict(cur)
            else_res = self._transfer_stmts(stmt.orelse, scope, else_active, cur_escaped)
            out_breaks.extend(else_res.breaks)
            out_continues.extend(else_res.continues)
            all_returns.extend(else_res.returns)
            all_raises.extend(else_res.raises)
            if else_res.falls:
                exits.append((else_res.state, else_res.escaped))
        else:
            exits.append((cur, cur_escaped))

        if exits:
            out_state, out_escaped = _merge_exit_records(exits, track_unbound=track_unbound)
            return _FlowResult(out_state, True, out_escaped, out_breaks, out_continues, all_returns, all_raises)
        return _FlowResult(cur, False, cur_escaped, out_breaks, out_continues, all_returns, all_raises)

    def _transfer_while(
        self,
        stmt: ast.While,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
        escaped: FrozenSet[LexicalScope],
    ) -> _FlowResult:
        cur = dict(active[scope])
        cur_escaped = escaped
        track_unbound = scope.kind == SCOPE_CLASS
        always_true = is_always_true_test(stmt.test)
        all_breaks: List[_ExitRecord] = []
        all_returns: List[_ExitRecord] = []
        all_raises: List[_ExitRecord] = []

        for _ in range(_MAX_LOOP_ITERS):
            iter_active = dict(active)
            iter_active[scope] = dict(cur)
            if expr_may_raise(stmt.test):
                self._record_may_raise_point(scope, iter_active[scope], cur_escaped)
            iter_esc = cur_escaped | self._visit_expr(stmt.test, scope, iter_active)
            body_res = self._transfer_stmts(stmt.body, scope, iter_active, iter_esc)
            all_breaks = body_res.breaks
            all_returns = body_res.returns
            all_raises = body_res.raises
            backedges: List[_ExitRecord] = list(body_res.continues)
            if body_res.falls:
                backedges.append((body_res.state, body_res.escaped))
            if not backedges:
                break
            nxt_state, nxt_escaped = _merge_exit_records([(cur, cur_escaped), *backedges], track_unbound=track_unbound)
            if nxt_state == cur and nxt_escaped == cur_escaped:
                break
            cur, cur_escaped = nxt_state, nxt_escaped

        out_breaks: List[_ExitRecord] = []
        out_continues: List[_ExitRecord] = []
        exits: List[_ExitRecord] = list(all_breaks)
        if not always_true:
            after_active = dict(active)
            after_active[scope] = dict(cur)
            after_esc = cur_escaped | self._visit_expr(stmt.test, scope, after_active)
            after_state = after_active[scope]
            if stmt.orelse:
                else_active = dict(active)
                else_active[scope] = dict(after_state)
                else_res = self._transfer_stmts(stmt.orelse, scope, else_active, after_esc)
                out_breaks.extend(else_res.breaks)
                out_continues.extend(else_res.continues)
                all_returns.extend(else_res.returns)
                all_raises.extend(else_res.raises)
                if else_res.falls:
                    exits.append((else_res.state, else_res.escaped))
            else:
                exits.append((after_state, after_esc))

        if exits:
            out_state, out_escaped = _merge_exit_records(exits, track_unbound=track_unbound)
            return _FlowResult(out_state, True, out_escaped, out_breaks, out_continues, all_returns, all_raises)
        return _FlowResult(cur, False, cur_escaped, out_breaks, out_continues, all_returns, all_raises)

    def _transfer_with(
        self,
        stmt: ast.AST,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
        escaped: FrozenSet[LexicalScope],
    ) -> _FlowResult:
        assert isinstance(stmt, (ast.With, ast.AsyncWith))
        is_async = isinstance(stmt, ast.AsyncWith)
        track_unbound = scope.kind == SCOPE_CLASS
        with_acc = _MayRaiseAcc(scope)
        any_suppress = False
        for item in stmt.items:
            if any_suppress:
                with_acc.merge(active[scope], escaped, track_unbound=track_unbound)
            self._record_may_raise_point(scope, active[scope], escaped)
            escaped = escaped | self._visit_expr(item.context_expr, scope, active)
            if any_suppress:
                with_acc.merge(active[scope], escaped, track_unbound=track_unbound)
            any_suppress = any_suppress or self._cm_may_suppress(item.context_expr, is_async, scope, active)
            if item.optional_vars is not None:
                if target_bind_may_raise(item.optional_vars):
                    self._record_may_raise_point(scope, active[scope], escaped)
                    if any_suppress:
                        with_acc.merge(active[scope], escaped, track_unbound=track_unbound)
                escaped = escaped | self._visit_target_loads(item.optional_vars, scope, active)
                for tname in _extract_target_names(item.optional_vars):
                    self._bind_name(tname, VALUE_SET, scope, active)
        if any_suppress:
            self._may_raise_stack.append(with_acc)
        try:
            body_res = self._transfer_stmts(stmt.body, scope, active, escaped)
        finally:
            if any_suppress:
                self._may_raise_stack.pop()
        if any_suppress and with_acc.state is not None:
            if body_res.falls:
                out_state = _merge_states(body_res.state, with_acc.state, track_unbound=track_unbound)
                out_escaped = body_res.escaped | with_acc.escaped
            else:
                out_state = with_acc.state
                out_escaped = with_acc.escaped
            return _FlowResult(
                out_state,
                True,
                out_escaped,
                body_res.breaks,
                body_res.continues,
                body_res.returns,
                body_res.raises,
            )
        return body_res

    def _run_finally_for_exits(
        self,
        finalbody: Sequence[ast.stmt],
        records: Sequence[_ExitRecord],
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
        *,
        track_unbound: bool,
    ) -> Tuple[List[_ExitRecord], List[_ExitRecord], List[_ExitRecord], List[_ExitRecord], List[_ExitRecord]]:
        """将挂起的退出记录（如 return/break/continue）经 finally 修正；返回 (仍挂起的记录, fin_breaks, fin_conts, fin_rets, fin_raises)。"""
        if not records:
            return [], [], [], [], []
        in_state, in_escaped = _merge_exit_records(records, track_unbound=track_unbound)
        fin_active = dict(active)
        fin_active[scope] = dict(in_state)
        fin_res = self._transfer_stmts(finalbody, scope, fin_active, in_escaped)
        kept = [(fin_res.state, fin_res.escaped)] if fin_res.falls else []
        return kept, fin_res.breaks, fin_res.continues, fin_res.returns, fin_res.raises

    def _transfer_try(
        self,
        stmt: ast.Try,
        scope: LexicalScope,
        active: Dict[LexicalScope, BindingState],
        escaped: FrozenSet[LexicalScope],
    ) -> _FlowResult:
        track_unbound = scope.kind == SCOPE_CLASS
        try_acc = _ExcAcc(scope, dict(active[scope]), escaped)
        self._exc_acc_stack.append(try_acc)
        has_bare_except = any(h.type is None for h in stmt.handlers)
        saved_may_raise: Optional[List[_MayRaiseAcc]] = None
        if has_bare_except and self._may_raise_stack:
            saved_may_raise = self._may_raise_stack
            self._may_raise_stack = [acc for acc in saved_may_raise if acc.scope is not scope]
        try:
            body_res = self._transfer_stmts(stmt.body, scope, active, escaped)
        finally:
            self._exc_acc_stack.pop()
            if saved_may_raise is not None:
                self._may_raise_stack = saved_may_raise
        for rec_state, rec_esc in [
            (body_res.state, body_res.escaped),
            *body_res.raises,
            *body_res.returns,
            *body_res.breaks,
            *body_res.continues,
        ]:
            try_acc.merge(rec_state, rec_esc, track_unbound=track_unbound)
        try_exc_state, try_exc_escaped = dict(try_acc.state), try_acc.escaped

        abrupt_acc = _ExcAcc(scope, dict(try_exc_state), try_exc_escaped)

        normal_outcomes: List[_ExitRecord] = []
        pending_breaks: List[_ExitRecord] = list(body_res.breaks)
        pending_continues: List[_ExitRecord] = list(body_res.continues)
        pending_returns: List[_ExitRecord] = list(body_res.returns)
        pending_raises: List[_ExitRecord] = list(body_res.raises)

        if body_res.falls:
            if stmt.orelse:
                else_active = dict(active)
                else_active[scope] = dict(body_res.state)
                else_acc = _ExcAcc(scope, dict(body_res.state), body_res.escaped)
                self._exc_acc_stack.append(else_acc)
                try:
                    else_res = self._transfer_stmts(stmt.orelse, scope, else_active, body_res.escaped)
                finally:
                    self._exc_acc_stack.pop()
                abrupt_acc.merge(else_acc.state, else_acc.escaped, track_unbound=track_unbound)
                pending_breaks.extend(else_res.breaks)
                pending_continues.extend(else_res.continues)
                pending_returns.extend(else_res.returns)
                pending_raises.extend(else_res.raises)
                if else_res.falls:
                    normal_outcomes.append((else_res.state, else_res.escaped))
            else:
                normal_outcomes.append((body_res.state, body_res.escaped))

        for handler in stmt.handlers:
            h_active = dict(active)
            h_active[scope] = dict(try_exc_state)
            h_esc = try_exc_escaped
            h_acc = _ExcAcc(scope, dict(try_exc_state), try_exc_escaped)
            self._exc_acc_stack.append(h_acc)
            try:
                if handler.type is not None:
                    if expr_may_raise(handler.type):
                        self._record_may_raise_point(scope, h_active[scope], h_esc)
                    h_esc = h_esc | self._visit_expr(handler.type, scope, h_active)
                if handler.name:
                    self._bind_name(handler.name, VALUE_SET, scope, h_active)
                h_res = self._transfer_stmts(handler.body, scope, h_active, h_esc)
            finally:
                self._exc_acc_stack.pop()
            abrupt_acc.merge(h_acc.state, h_acc.escaped, track_unbound=track_unbound)
            pending_breaks.extend(h_res.breaks)
            pending_continues.extend(h_res.continues)
            pending_returns.extend(h_res.returns)
            pending_raises.extend(h_res.raises)
            if h_res.falls:
                normal_outcomes.append((h_res.state, h_res.escaped))

        abrupt_state, abrupt_escaped = abrupt_acc.state, abrupt_acc.escaped

        if not stmt.finalbody:
            self._record_exc_point(scope, abrupt_state, abrupt_escaped)
            if normal_outcomes:
                out_state, out_escaped = _merge_exit_records(normal_outcomes, track_unbound=track_unbound)
                return _FlowResult(
                    out_state, True, out_escaped, pending_breaks, pending_continues, pending_returns, pending_raises
                )
            return _FlowResult(
                abrupt_state, False, abrupt_escaped, pending_breaks, pending_continues, pending_returns, pending_raises
            )

        out_breaks: List[_ExitRecord] = []
        out_continues: List[_ExitRecord] = []
        out_returns: List[_ExitRecord] = []
        out_raises: List[_ExitRecord] = []
        ran_fin_norm: Optional[Tuple[BindingState, FrozenSet[LexicalScope], _FlowResult]] = None

        # 1. 正常落出路径经 finally 转换（唯一决定 try/finally 后继环境）
        if normal_outcomes:
            norm_state, norm_escaped = _merge_exit_records(normal_outcomes, track_unbound=track_unbound)
            fin_active = dict(active)
            fin_active[scope] = dict(norm_state)
            fin_norm = self._transfer_stmts(stmt.finalbody, scope, fin_active, norm_escaped)
            ran_fin_norm = (norm_state, norm_escaped, fin_norm)
            out_state = fin_norm.state
            out_escaped = fin_norm.escaped
            out_falls = fin_norm.falls
            out_breaks.extend(fin_norm.breaks)
            out_continues.extend(fin_norm.continues)
            out_returns.extend(fin_norm.returns)
            out_raises.extend(fin_norm.raises)
        else:
            out_state = abrupt_state
            out_escaped = abrupt_escaped
            out_falls = False

        # 2. 挂起的 return / break / continue 各自经 finally 修正后再发布
        kept_rets, b1, c1, r1, e1 = self._run_finally_for_exits(
            stmt.finalbody, pending_returns, scope, active, track_unbound=track_unbound
        )
        out_returns.extend(kept_rets)
        out_breaks.extend(b1)
        out_continues.extend(c1)
        out_returns.extend(r1)
        out_raises.extend(e1)

        kept_brks, b2, c2, r2, e2 = self._run_finally_for_exits(
            stmt.finalbody, pending_breaks, scope, active, track_unbound=track_unbound
        )
        out_breaks.extend(kept_brks)
        out_breaks.extend(b2)
        out_continues.extend(c2)
        out_returns.extend(r2)
        out_raises.extend(e2)

        kept_cnts, b3, c3, r3, e3 = self._run_finally_for_exits(
            stmt.finalbody, pending_continues, scope, active, track_unbound=track_unbound
        )
        out_continues.extend(kept_cnts)
        out_breaks.extend(b3)
        out_continues.extend(c3)
        out_returns.extend(r3)
        out_raises.extend(e3)

        # 3. 异常穿透路径仅用于记录 finally 内部读取与吞异常跳转，绝不污染正常后继 out_state
        if ran_fin_norm is not None and ran_fin_norm[0] == abrupt_state and ran_fin_norm[1] == abrupt_escaped:
            fin_exc = ran_fin_norm[2]
            if fin_exc.falls:
                out_raises.append((fin_exc.state, fin_exc.escaped))
                self._record_exc_point(scope, fin_exc.state, fin_exc.escaped)
        else:
            fin_exc_active = dict(active)
            fin_exc_active[scope] = dict(abrupt_state)
            fin_exc = self._transfer_stmts(stmt.finalbody, scope, fin_exc_active, abrupt_escaped)
            out_breaks.extend(fin_exc.breaks)
            out_continues.extend(fin_exc.continues)
            out_returns.extend(fin_exc.returns)
            out_raises.extend(fin_exc.raises)
            if fin_exc.falls:
                out_raises.append((fin_exc.state, fin_exc.escaped))
                self._record_exc_point(scope, fin_exc.state, fin_exc.escaped)

        return _FlowResult(out_state, out_falls, out_escaped, out_breaks, out_continues, out_returns, out_raises)


class ModuleBindingIndex:
    """全仓流敏感词法绑定、定义点锚点与跨模块导出解析索引。"""

    def __init__(
        self,
        module_scopes: Dict[str, Dict[int, LexicalScope]],
        use_bindings: Dict[str, Dict[int, FrozenSet[BindingAtom]]],
        def_snapshots: Dict[int, ScopeSnapshot],
        delivered: Dict[LexicalScope, ScopeSnapshot],
        escaped_scopes: Set[LexicalScope],
        escape_bindings: Dict[LexicalScope, ScopeSnapshot],
        module_exports: Dict[str, BindingState],
        known_modules: Set[str],
        called_param_slots: Dict[str, CalledParamSlots],
        indexed_rels: FrozenSet[str],
        root_heads: FrozenSet[str],
    ) -> None:
        self.module_scopes = module_scopes
        self.use_bindings = use_bindings
        self.def_snapshots = def_snapshots
        self.delivered = delivered
        self.escaped_scopes = escaped_scopes
        self.escape_bindings = escape_bindings
        self.module_exports = module_exports
        self.known_modules = known_modules
        self.called_param_slots = called_param_slots
        self.indexed_rels = indexed_rels
        self.root_heads = root_heads
        self._resolved_cache: Dict[BindingAtom, FrozenSet[BindingAtom]] = {}

    def raw_name_bindings(self, rel: str, name_node: ast.Name, scope: LexicalScope) -> FrozenSet[BindingAtom]:
        owner = scope.binding_scope(name_node.id)
        if owner is None:
            return frozenset()
        recorded = self.use_bindings[rel].get(id(name_node))
        if recorded is not None:
            return recorded
        if owner.kind == SCOPE_CLASS:
            mod_scope = owner.module_scope()
            if mod_scope.binding_scope(name_node.id) is None:
                return frozenset()
            return _resolve_free_var_atoms(
                name_node.id, scope, mod_scope, self.delivered, self.escaped_scopes, self.escape_bindings
            )
        return _resolve_free_var_atoms(
            name_node.id, scope, owner, self.delivered, self.escaped_scopes, self.escape_bindings
        )

    def resolve_atom(
        self, atom: BindingAtom, visited: FrozenSet[Tuple[str, str]] = frozenset()
    ) -> FrozenSet[BindingAtom]:
        if not visited and atom in self._resolved_cache:
            return self._resolved_cache[atom]
        if atom.kind != "import_attr":
            return frozenset((atom,))
        key = (atom.target, atom.attr)
        if key in visited:
            return VALUE_SET
        next_visited = visited | {key}
        result: FrozenSet[BindingAtom]
        if atom.target in self.module_exports:
            exported = self.module_exports[atom.target].get(atom.attr)
            if exported:
                out: Set[BindingAtom] = set()
                for sub in exported:
                    out.update(self.resolve_atom(sub, next_visited))
                result = frozenset(out) if out else VALUE_SET
            else:
                submod = f"{atom.target}.{atom.attr}" if atom.target else atom.attr
                if submod in self.known_modules:
                    result = frozenset((BindingAtom("import_module", submod),))
                else:
                    result = VALUE_SET
        else:
            submod = f"{atom.target}.{atom.attr}" if atom.target else atom.attr
            if submod in self.known_modules:
                result = frozenset((BindingAtom("import_module", submod),))
            else:
                result = frozenset((atom,))
        if not visited:
            self._resolved_cache[atom] = result
        return result

    def resolve_atoms(self, atoms: FrozenSet[BindingAtom]) -> FrozenSet[BindingAtom]:
        if not atoms:
            return frozenset()
        out: Set[BindingAtom] = set()
        for atom in atoms:
            out.update(self.resolve_atom(atom))
        return frozenset(out)

    def resolve_name_node(self, rel: str, name_node: ast.Name, scope: LexicalScope) -> FrozenSet[BindingAtom]:
        return self.resolve_atoms(self.raw_name_bindings(rel, name_node, scope))

    def resolve_module_attr(self, mod_name: str, attr: str) -> FrozenSet[BindingAtom]:
        return self.resolve_atom(BindingAtom("import_attr", mod_name, attr))

    def resolve_expr_atoms(self, rel: str, expr: ast.expr, scope: LexicalScope) -> FrozenSet[BindingAtom]:
        if isinstance(expr, ast.Name):
            return self.resolve_name_node(rel, expr, scope)
        if isinstance(expr, ast.Attribute):
            base = self.resolve_expr_atoms(rel, expr.value, scope)
            out: Set[BindingAtom] = set()
            for atom in base:
                if atom.kind == "import_module":
                    out.update(self.resolve_module_attr(atom.target, expr.attr))
            return frozenset(out)
        if isinstance(expr, ast.IfExp):
            return self.resolve_expr_atoms(rel, expr.body, scope) | self.resolve_expr_atoms(rel, expr.orelse, scope)
        return frozenset()

    def lazy_callbacks_of_expr(self, rel: str, expr: ast.expr, scope: LexicalScope) -> Set[str]:
        """返回消费表达式携带的全部惰性迭代器回调 ``qual``（供类型消解与消费点投递共用）。"""
        if isinstance(expr, ast.Name):
            return {atom.target for atom in self.raw_name_bindings(rel, expr, scope) if atom.kind == "lazy_iter"}
        if isinstance(expr, ast.IfExp):
            return self.lazy_callbacks_of_expr(rel, expr.body, scope) | self.lazy_callbacks_of_expr(
                rel, expr.orelse, scope
            )
        if isinstance(expr, ast.BoolOp):
            out: Set[str] = set()
            for val in expr.values:
                out.update(self.lazy_callbacks_of_expr(rel, val, scope))
            return out
        if isinstance(expr, ast.Call):
            lazy_name = is_unshadowed_builtin(expr.func, scope, LAZY_ITER_BUILTINS)
            if lazy_name is not None:
                out = set()
                if expr.args and not isinstance(expr.args[0], ast.Starred):
                    cb = expr.args[0]
                    if not (lazy_name == "filter" and isinstance(cb, ast.Constant) and cb.value is None):
                        out.update(a.target for a in self.resolve_expr_atoms(rel, cb, scope) if a.kind == "func")
                for arg in expr.args[1:]:
                    if not isinstance(arg, ast.Starred):
                        out.update(self.lazy_callbacks_of_expr(rel, arg, scope))
                return out
            if is_two_arg_iter_call(expr, scope):
                return {a.target for a in self.resolve_expr_atoms(rel, expr.args[0], scope) if a.kind == "func"}
            pass_name = is_unshadowed_builtin(expr.func, scope, PASSTHROUGH_ITER_BUILTINS)
            if pass_name is not None:
                out = set()
                for arg in expr.args:
                    if not isinstance(arg, ast.Starred):
                        out.update(self.lazy_callbacks_of_expr(rel, arg, scope))
                if pass_name == "enumerate":
                    for kw in expr.keywords:
                        if kw.arg == "iterable":
                            out.update(self.lazy_callbacks_of_expr(rel, kw.value, scope))
                return out
        return set()

    def _resolve_module_at_snap(
        self,
        snap: Optional[ScopeSnapshot],
        mod_scope: LexicalScope,
        name: str,
    ) -> Optional[FrozenSet[BindingAtom]]:
        if snap is not None and mod_scope in snap and name in snap[mod_scope]:
            return snap[mod_scope][name]
        if name in mod_scope.final_bindings:
            return mod_scope.final_bindings[name]
        return None

    def resolve_at_def(self, def_node: ast.AST, name: str, scope: LexicalScope) -> FrozenSet[BindingAtom]:
        """按 ``ClassDef``/``FunctionDef``/``Lambda`` 定义执行点词法绑定快照解析名称（前向引用回退终态）。"""
        snap = self.def_snapshots.get(id(def_node))
        owner = scope.binding_scope(name)
        if owner is None:
            return frozenset()
        if owner.kind == SCOPE_CLASS:
            local_atoms = (
                snap[owner].get(name) if (snap is not None and owner in snap) else owner.final_bindings.get(name)
            )
            mod_atoms = self._resolve_module_at_snap(snap, owner.module_scope(), name)
            merged = _resolve_class_fallback_atoms(local_atoms, mod_atoms)
            return self.resolve_atoms(merged) if merged else frozenset()
        if snap is not None and owner in snap and name in snap[owner]:
            return self.resolve_atoms(snap[owner][name])
        return self.resolve_atoms(owner.final_bindings.get(name, frozenset()))

    def resolve_in_scope(self, name: str, scope: LexicalScope) -> FrozenSet[BindingAtom]:
        owner = scope.binding_scope(name)
        if owner is None:
            return frozenset()
        if owner.kind == SCOPE_CLASS:
            local_atoms = owner.final_bindings.get(name)
            mod_scope = owner.module_scope()
            mod_atoms = mod_scope.final_bindings.get(name)
            merged = _resolve_class_fallback_atoms(local_atoms, mod_atoms)
            return self.resolve_atoms(merged) if merged else frozenset()
        if owner is scope:
            return self.resolve_atoms(owner.final_bindings.get(name, frozenset()))
        if owner.kind == SCOPE_MODULE:
            caller = scope.enclosing_callable()
            deliv = self.delivered.get(caller, {}).get(owner, {}).get(name, frozenset())
            final = owner.final_bindings.get(name, frozenset())
            return self.resolve_atoms(deliv | final)
        return self.resolve_atoms(
            _resolve_free_var_atoms(name, scope, owner, self.delivered, self.escaped_scopes, self.escape_bindings)
        )


def build_module_binding_index(
    parsed_by_rel: Mapping[str, ParsedSource],
    node_to_qual: Dict[int, str],
) -> ModuleBindingIndex:
    """为全仓模块一次性构建词法作用域、使用点可达绑定、定义点锚点与模块终态导出表。"""
    indexed_rels = frozenset(parsed_by_rel.keys())
    root_heads = root_module_heads(indexed_rels)
    module_scopes: Dict[str, Dict[int, LexicalScope]] = {
        rel: _scan_scope_ownership(parsed.tree) for rel, parsed in parsed_by_rel.items()
    }
    called_param_slots, static_func_exports = _prescan_called_param_slots(
        parsed_by_rel, module_scopes, node_to_qual, indexed_rels, root_heads
    )

    use_bindings: Dict[str, Dict[int, FrozenSet[BindingAtom]]] = {}
    def_snapshots: Dict[int, ScopeSnapshot] = {}
    delivered: Dict[LexicalScope, ScopeSnapshot] = {}
    escaped_scopes: Set[LexicalScope] = set()
    escape_bindings: Dict[LexicalScope, ScopeSnapshot] = {}
    module_exports: Dict[str, BindingState] = {}
    known_modules: Set[str] = set()
    for rel, parsed in parsed_by_rel.items():
        scopes = module_scopes[rel]
        class_labels = collect_class_labels(parsed.tree, parsed.tc_ifs)
        analyzer = _ScopeFlowAnalyzer(
            rel,
            scopes,
            node_to_qual,
            parsed.tc_ifs,
            class_labels,
            called_param_slots,
            static_func_exports,
            indexed_rels,
            root_heads,
        )
        analyzer.analyze_module(parsed.tree)
        use_bindings[rel] = analyzer.use_bindings
        def_snapshots.update(analyzer.def_snapshots)
        delivered.update(analyzer.delivered)
        escaped_scopes.update(analyzer.escaped_scopes)
        escape_bindings.update(analyzer.escape_bindings)
        mod_name = module_name_from_rel(rel)
        mod_scope = scopes[id(parsed.tree)]
        module_exports[mod_name] = dict(mod_scope.final_bindings)
        known_modules.add(mod_name)
        parts = mod_name.split(".")
        for idx in range(1, len(parts)):
            prefix = ".".join(parts[:idx])
            if prefix:
                known_modules.add(prefix)
    return ModuleBindingIndex(
        module_scopes,
        use_bindings,
        def_snapshots,
        delivered,
        escaped_scopes,
        escape_bindings,
        module_exports,
        known_modules,
        called_param_slots,
        indexed_rels,
        root_heads,
    )


@dataclass
class ScopedSites:
    """按具体 AST 使用点身份与词法作用域收集的调用与函数引用。"""

    bare_calls: List[Tuple[ast.Name, LexicalScope]]
    references: List[Tuple[ast.Name, LexicalScope]]
    decorated_defs: List[ast.AST]
    attr_calls: List[Tuple[ast.Call, LexicalScope]]
    dynamic: Set[str]
    node_scopes: Dict[int, LexicalScope]


def expr_may_raise(node: ast.AST) -> bool:
    """判断单个表达式求值是否可能抛出运行时异常（纯字面量/局部名读取返回 False）。"""
    if isinstance(node, (ast.Constant, ast.Name)):
        return False
    if isinstance(node, ast.UnaryOp):
        if isinstance(node.operand, ast.Constant) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Not)):
            return False
        return True
    if isinstance(
        node,
        (
            ast.Call,
            ast.Subscript,
            ast.Attribute,
            ast.BinOp,
            ast.Compare,
            ast.Await,
            ast.Yield,
            ast.YieldFrom,
            ast.Starred,
            ast.FormattedValue,
            ast.ListComp,
            ast.SetComp,
            ast.DictComp,
            ast.GeneratorExp,
        ),
    ):
        return True
    if isinstance(node, ast.Lambda):
        defaults = [*node.args.defaults, *(v for v in node.args.kw_defaults if v is not None)]
        return any(expr_may_raise(d) for d in defaults)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(expr_may_raise(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return any(k is None or expr_may_raise(k) for k in node.keys) or any(expr_may_raise(v) for v in node.values)
    if isinstance(node, ast.BoolOp):
        return any(expr_may_raise(v) for v in node.values)
    if isinstance(node, ast.IfExp):
        return expr_may_raise(node.test) or expr_may_raise(node.body) or expr_may_raise(node.orelse)
    if isinstance(node, ast.NamedExpr):
        return expr_may_raise(node.value)
    if isinstance(node, ast.JoinedStr):
        return any(expr_may_raise(v) for v in node.values)
    return True


def target_bind_may_raise(target: ast.AST) -> bool:
    """判断赋值/绑定目标自身（属性写入、下标写入或序列解包）是否可能抛异常。"""
    return not isinstance(target, ast.Name)


def assign_target_may_raise(target: ast.AST, value: ast.expr) -> bool:
    """判断赋值语句目标绑定是否可能抛异常（排除等长纯字面量元组/列表解包到局部名）。"""
    if isinstance(target, ast.Name):
        return False
    if (
        isinstance(target, (ast.Tuple, ast.List))
        and isinstance(value, (ast.Tuple, ast.List))
        and len(target.elts) == len(value.elts)
        and not any(isinstance(e, ast.Starred) for e in value.elts)
        and all(isinstance(te, ast.Name) for te in target.elts)
    ):
        return False
    return True


def _stmt_may_raise(
    stmt: ast.stmt,
    tc_ifs: Mapping[int, bool],
    cache: Dict[int, Tuple[bool, bool]],
) -> bool:
    if isinstance(stmt, (ast.Pass, ast.Break, ast.Continue, ast.Global, ast.Nonlocal)):
        return False
    if isinstance(stmt, (ast.Raise, ast.Assert, ast.AugAssign, ast.Delete, ast.Import, ast.ImportFrom)):
        return True
    if isinstance(stmt, (ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, ast.ClassDef)):
        return True
    if isinstance(stmt, ast.Return):
        return stmt.value is not None and expr_may_raise(stmt.value)
    if isinstance(stmt, ast.Expr):
        return expr_may_raise(stmt.value)
    if isinstance(stmt, ast.Assign):
        return expr_may_raise(stmt.value) or any(assign_target_may_raise(t, stmt.value) for t in stmt.targets)
    if isinstance(stmt, ast.AnnAssign):
        return target_bind_may_raise(stmt.target) or (stmt.value is not None and expr_may_raise(stmt.value))
    if isinstance(stmt, _FUNCTION_NODES):
        defaults = [*stmt.args.defaults, *(v for v in stmt.args.kw_defaults if v is not None)]
        return bool(stmt.decorator_list) or any(expr_may_raise(d) for d in defaults)
    if isinstance(stmt, ast.If):
        if id(stmt) in tc_ifs:
            (run_arm,) = runtime_if_branches(stmt, tc_ifs)
            return _block_may_raise(_reachable_stmts(run_arm, tc_ifs, cache), tc_ifs, cache)
        return (
            expr_may_raise(stmt.test)
            or _block_may_raise(_reachable_stmts(stmt.body, tc_ifs, cache), tc_ifs, cache)
            or _block_may_raise(_reachable_stmts(stmt.orelse, tc_ifs, cache), tc_ifs, cache)
        )
    if isinstance(stmt, ast.While):
        if expr_may_raise(stmt.test) or _block_may_raise(_reachable_stmts(stmt.body, tc_ifs, cache), tc_ifs, cache):
            return True
        return (not is_always_true_test(stmt.test)) and _block_may_raise(
            _reachable_stmts(stmt.orelse, tc_ifs, cache), tc_ifs, cache
        )
    if isinstance(stmt, ast.Try):
        body_stmts, b_falls, _ = _analyze_block(stmt.body, tc_ifs, cache)
        has_bare_except = any(h.type is None for h in stmt.handlers)
        if not has_bare_except and _block_may_raise(body_stmts, tc_ifs, cache):
            return True
        if b_falls and _block_may_raise(_reachable_stmts(stmt.orelse, tc_ifs, cache), tc_ifs, cache):
            return True
        for handler in stmt.handlers:
            if handler.type is not None and expr_may_raise(handler.type):
                return True
            if _block_may_raise(_reachable_stmts(handler.body, tc_ifs, cache), tc_ifs, cache):
                return True
        return _block_may_raise(_reachable_stmts(stmt.finalbody, tc_ifs, cache), tc_ifs, cache)
    return True


def _block_may_raise(
    stmts: Sequence[ast.stmt],
    tc_ifs: Mapping[int, bool],
    cache: Dict[int, Tuple[bool, bool]],
) -> bool:
    return any(_stmt_may_raise(stmt, tc_ifs, cache) for stmt in stmts)


def _stmt_outcome(
    stmt: ast.stmt,
    tc_ifs: Mapping[int, bool],
    cache: Dict[int, Tuple[bool, bool]],
) -> Tuple[bool, bool]:
    """返回单条语句的 ``(falls, has_break)`` 可达性摘要（供调用点与运行体收集共用）。"""
    key = id(stmt)
    cached = cache.get(key)
    if cached is not None:
        return cached
    if isinstance(stmt, (ast.Return, ast.Raise, ast.Continue)):
        res = (False, False)
    elif isinstance(stmt, ast.Break):
        res = (False, True)
    elif isinstance(stmt, ast.If):
        if key in tc_ifs:
            (run_arm,) = runtime_if_branches(stmt, tc_ifs)
            _, falls, has_break = _analyze_block(run_arm, tc_ifs, cache)
            res = (falls, has_break)
        else:
            _, b_falls, b_break = _analyze_block(stmt.body, tc_ifs, cache)
            _, e_falls, e_break = _analyze_block(stmt.orelse, tc_ifs, cache)
            res = (b_falls or e_falls, b_break or e_break)
    elif isinstance(stmt, ast.While):
        _, _b_falls, b_break = _analyze_block(stmt.body, tc_ifs, cache)
        if is_always_true_test(stmt.test):
            res = (b_break, False)
        else:
            _, e_falls, e_break = _analyze_block(stmt.orelse, tc_ifs, cache)
            res = (b_break or e_falls, e_break)
    elif isinstance(stmt, (ast.For, ast.AsyncFor)):
        _, _b_falls, b_break = _analyze_block(stmt.body, tc_ifs, cache)
        _, e_falls, e_break = _analyze_block(stmt.orelse, tc_ifs, cache)
        res = (b_break or e_falls, e_break)
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        body_stmts, b_falls, b_break = _analyze_block(stmt.body, tc_ifs, cache)
        if b_falls:
            res = (True, b_break)
        else:
            may_raise = (
                len(stmt.items) > 1
                or any(
                    item.optional_vars is not None and target_bind_may_raise(item.optional_vars) for item in stmt.items
                )
                or _block_may_raise(body_stmts, tc_ifs, cache)
            )
            res = (may_raise, b_break)
    elif isinstance(stmt, ast.Try):
        _, b_falls, b_break = _analyze_block(stmt.body, tc_ifs, cache)
        if b_falls:
            _, e_falls, e_break = _analyze_block(stmt.orelse, tc_ifs, cache)
        else:
            e_falls, e_break = False, False
        h_falls = False
        h_break = False
        for handler in stmt.handlers:
            _, hf, hb = _analyze_block(handler.body, tc_ifs, cache)
            h_falls = h_falls or hf
            h_break = h_break or hb
        pre_falls = e_falls or h_falls
        pre_break = b_break or e_break or h_break
        if stmt.finalbody:
            _, f_falls, f_break = _analyze_block(stmt.finalbody, tc_ifs, cache)
            res = (pre_falls and f_falls, f_break or (pre_break and f_falls))
        else:
            res = (pre_falls, pre_break)
    else:
        res = (True, False)
    cache[key] = res
    return res


def _analyze_block(
    stmts: Sequence[ast.stmt],
    tc_ifs: Mapping[int, bool],
    cache: Dict[int, Tuple[bool, bool]],
) -> Tuple[List[ast.stmt], bool, bool]:
    """返回语句块的可达前缀及整体 ``(falls, has_break)``。"""
    reachable: List[ast.stmt] = []
    has_break = False
    for stmt in stmts:
        reachable.append(stmt)
        falls, stmt_break = _stmt_outcome(stmt, tc_ifs, cache)
        has_break = has_break or stmt_break
        if not falls:
            return reachable, False, has_break
    return reachable, True, has_break


def _reachable_stmts(
    stmts: Sequence[ast.stmt],
    tc_ifs: Mapping[int, bool],
    cache: Dict[int, Tuple[bool, bool]],
) -> List[ast.stmt]:
    reachable, _, _ = _analyze_block(stmts, tc_ifs, cache)
    return reachable


def _runtime_children(
    node: ast.AST,
    tc_ifs: Mapping[int, bool],
    cache: Dict[int, Tuple[bool, bool]],
) -> List[ast.AST]:
    """与 ``walk_runtime_body`` 严格对称的单节点可达运行期子列表（跳过静态臂、死语句与类型注解）。"""
    if isinstance(node, ast.If):
        if id(node) in tc_ifs:
            out: List[ast.AST] = []
            for arm in runtime_if_branches(node, tc_ifs):
                out.extend(_reachable_stmts(arm, tc_ifs, cache))
            return out
        return [
            node.test,
            *_reachable_stmts(node.body, tc_ifs, cache),
            *_reachable_stmts(node.orelse, tc_ifs, cache),
        ]
    if isinstance(node, ast.While):
        body = _reachable_stmts(node.body, tc_ifs, cache)
        if is_always_true_test(node.test):
            return [node.test, *body]
        return [node.test, *body, *_reachable_stmts(node.orelse, tc_ifs, cache)]
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return [
            node.target,
            node.iter,
            *_reachable_stmts(node.body, tc_ifs, cache),
            *_reachable_stmts(node.orelse, tc_ifs, cache),
        ]
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return [*node.items, *_reachable_stmts(node.body, tc_ifs, cache)]
    if isinstance(node, ast.Try):
        body_stmts, b_falls, _ = _analyze_block(node.body, tc_ifs, cache)
        out = [*body_stmts, *node.handlers]
        if b_falls:
            out.extend(_reachable_stmts(node.orelse, tc_ifs, cache))
        out.extend(_reachable_stmts(node.finalbody, tc_ifs, cache))
        return out
    if isinstance(node, ast.ExceptHandler):
        out = []
        if node.type is not None:
            out.append(node.type)
        out.extend(_reachable_stmts(node.body, tc_ifs, cache))
        return out
    if isinstance(node, ast.AnnAssign):
        children: List[ast.AST] = [node.target]
        if node.value is not None:
            children.append(node.value)
        return children
    return list(ast.iter_child_nodes(node))


def _reachable_root_nodes(
    fnode: ast.AST,
    tc_ifs: Mapping[int, bool],
    cache: Dict[int, Tuple[bool, bool]],
) -> List[ast.AST]:
    if isinstance(fnode, ast.Lambda):
        return [fnode.body]
    if isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module, ast.ClassDef)):
        return list(_reachable_stmts(fnode.body, tc_ifs, cache))
    return []


def collect_scoped_sites(
    fnode: ast.AST,
    scopes: Dict[int, LexicalScope],
    tc_ifs: Mapping[int, bool],
) -> ScopedSites:
    """保留每个可达调用点与引用的精确 AST 节点身份与词法作用域（跳过静态臂与不可达死语句）。"""
    bare_calls: List[Tuple[ast.Name, LexicalScope]] = []
    references: List[Tuple[ast.Name, LexicalScope]] = []
    decorated_defs: List[ast.AST] = []
    attr_calls: List[Tuple[ast.Call, LexicalScope]] = []
    dynamic: Set[str] = set()
    node_scopes: Dict[int, LexicalScope] = {}
    reach_cache: Dict[int, Tuple[bool, bool]] = {}

    def remember_names(values: Iterable[ast.expr], scope: LexicalScope) -> None:
        for value in values:
            if isinstance(value, ast.Name) and isinstance(value.ctx, ast.Load):
                references.append((value, scope))

    def walk(node: ast.AST, scope: LexicalScope) -> None:
        node_scopes[id(node)] = scope
        if isinstance(node, (*_FUNCTION_NODES, ast.Lambda, ast.ClassDef)):
            if isinstance(node, _FUNCTION_NODES) and node.decorator_list:
                decorated_defs.append(node)
            return
        if isinstance(node, _COMPREHENSION_NODES):
            walk(node.generators[0].iter, scope)
            comp_scope = scopes[id(node)]
            for index, generator in enumerate(node.generators):
                walk(generator.target, comp_scope)
                if index:
                    walk(generator.iter, comp_scope)
                for cond in generator.ifs:
                    walk(cond, comp_scope)
            if isinstance(node, ast.DictComp):
                walk(node.key, comp_scope)
                walk(node.value, comp_scope)
            else:
                walk(node.elt, comp_scope)
            return
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                bare_calls.append((node.func, scope))
                if node.func.id in ("getattr", "__import__", "import_module"):
                    dynamic.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                attr_calls.append((node, scope))
                if node.func.attr in ("getattr", "__import__", "import_module"):
                    dynamic.add(node.func.attr)
            remember_names(node.args, scope)
            remember_names((k.value for k in node.keywords), scope)
        elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            remember_names(node.elts, scope)
        elif isinstance(node, ast.Dict):
            remember_names(node.values, scope)
        elif isinstance(node, ast.Return) and node.value is not None:
            if isinstance(node.value, ast.Name):
                references.append((node.value, scope))
        for child in _runtime_children(node, tc_ifs, reach_cache):
            walk(child, scope)

    root_scope = scopes[id(fnode)]
    for item in _reachable_root_nodes(fnode, tc_ifs, reach_cache):
        walk(item, root_scope)
    return ScopedSites(bare_calls, references, decorated_defs, attr_calls, dynamic, node_scopes)


def receiver_text(node: ast.AST) -> str:
    """返回保守、稳定的接收者显示文本；不充当绑定或调用点身份。"""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = receiver_text(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        callee = receiver_text(node.func)
        return f"{callee}()" if callee else "<call>()"
    if isinstance(node, ast.Subscript):
        base = receiver_text(node.value)
        return f"{base}[]" if base else "<subscript>"
    return f"<{node.__class__.__name__}>"


def call_name(func: ast.AST) -> Tuple[str, str]:
    if isinstance(func, ast.Name):
        return func.id, "bare"
    if isinstance(func, ast.Attribute):
        return func.attr, "attr"
    return "", ""


def walk_runtime_body(fnode: ast.AST, tc_ifs: Mapping[int, bool]) -> Iterator[ast.AST]:
    """遍历当前 callable 的可达运行体（跳过静态 ``TYPE_CHECKING`` 臂、不可达死语句与嵌套定义体）。"""
    reach_cache: Dict[int, Tuple[bool, bool]] = {}
    stack: List[ast.AST] = list(reversed(_reachable_root_nodes(fnode, tc_ifs, reach_cache)))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(reversed(_runtime_children(node, tc_ifs, reach_cache)))


def _collect_effective_returns_block(
    stmts: Sequence[ast.stmt],
    tc_ifs: Mapping[int, bool],
    cache: Dict[int, Tuple[bool, bool]],
) -> List[ast.expr]:
    out: List[ast.expr] = []
    for stmt in _reachable_stmts(stmts, tc_ifs, cache):
        if isinstance(stmt, ast.Return):
            if stmt.value is not None:
                out.append(stmt.value)
        elif isinstance(stmt, ast.If):
            for arm in runtime_if_branches(stmt, tc_ifs):
                out.extend(_collect_effective_returns_block(arm, tc_ifs, cache))
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            out.extend(_collect_effective_returns_block(stmt.body, tc_ifs, cache))
            out.extend(_collect_effective_returns_block(stmt.orelse, tc_ifs, cache))
        elif isinstance(stmt, ast.While):
            out.extend(_collect_effective_returns_block(stmt.body, tc_ifs, cache))
            if not is_always_true_test(stmt.test):
                out.extend(_collect_effective_returns_block(stmt.orelse, tc_ifs, cache))
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            out.extend(_collect_effective_returns_block(stmt.body, tc_ifs, cache))
        elif isinstance(stmt, ast.Try):
            pre_rets: List[ast.expr] = []
            body_stmts, b_falls, _ = _analyze_block(stmt.body, tc_ifs, cache)
            pre_rets.extend(_collect_effective_returns_block(body_stmts, tc_ifs, cache))
            if b_falls:
                pre_rets.extend(_collect_effective_returns_block(stmt.orelse, tc_ifs, cache))
            for handler in stmt.handlers:
                pre_rets.extend(_collect_effective_returns_block(handler.body, tc_ifs, cache))
            if stmt.finalbody:
                fin_stmts, f_falls, _ = _analyze_block(stmt.finalbody, tc_ifs, cache)
                if f_falls:
                    out.extend(pre_rets)
                out.extend(_collect_effective_returns_block(fin_stmts, tc_ifs, cache))
            else:
                out.extend(pre_rets)
    return out


def collect_effective_returns(fnode: ast.AST, tc_ifs: Mapping[int, bool]) -> List[ast.expr]:
    """收集函数真正生效的返回表达式（剔除被 ``finally`` 必定 ``return``/``raise``/``break`` 覆写的挂起返回）。"""
    if isinstance(fnode, ast.Lambda):
        return [fnode.body]
    if isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef)):
        cache: Dict[int, Tuple[bool, bool]] = {}
        return _collect_effective_returns_block(fnode.body, tc_ifs, cache)
    return []


def func_always_returns_falsy(fnode: ast.AST, tc_ifs: Mapping[int, bool]) -> bool:
    """判断函数（如仓内 ``__exit__``/``__aexit__``）是否可证必然返回假值/``None``。"""
    if not isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    for dec in fnode.decorator_list:
        if receiver_text(dec).split(".")[-1] not in ("staticmethod", "classmethod"):
            return False
    for node in walk_runtime_body(fnode, tc_ifs):
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            return False
    for expr in collect_effective_returns(fnode, tc_ifs):
        if not (isinstance(expr, ast.Constant) and not bool(expr.value)):
            return False
    return True


class RuntimeBody:
    """只走一次运行期 AST，跨函数类型传播与数据流分析共用所需的节点。"""

    def __init__(self, fnode: ast.AST, tc_ifs: Mapping[int, bool]) -> None:
        self.calls: List[ast.Call] = []
        self.bindings: List[ast.AST] = []
        self.effective_returns: List[ast.expr] = collect_effective_returns(fnode, tc_ifs)
        self.nested: List[CallableNode] = []
        self.attributes: List[ast.Attribute] = []
        self.identifiers: Set[str] = set()
        for node in walk_runtime_body(fnode, tc_ifs):
            if isinstance(node, ast.Name):
                self.identifiers.add(node.id)
            elif isinstance(node, ast.Attribute):
                self.identifiers.add(node.attr)
                if isinstance(node.ctx, ast.Load):
                    self.attributes.append(node)
            elif isinstance(node, ast.Call):
                self.calls.append(node)
            elif isinstance(node, (ast.stmt, ast.Lambda)):
                self._binding_or_definition(node)

    def _binding_or_definition(self, node: ast.AST) -> None:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.With, ast.AsyncWith)):
            self.bindings.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            self.nested.append(node)
