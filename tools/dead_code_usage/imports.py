"""模块索引与模块级名字的静态符号解析。

``module_symbols`` 沿 ``from x import y`` / ``import x`` 链追到名字最终指向的定义（函数、类、模块、
模块级变量或仓库外符号）。模块顶层的顺序无条件重赋值会替换旧绑定，条件分支保留并集；
每个类/函数/lambda 在定义执行点保存当时顶层绑定快照 ``def_envs``，支持定义时求值与前向引用分离；
``TYPE_CHECKING`` 静态臂统一由 ``source_ast.ParsedSource.tc_ifs`` 裁剪，只供类型注解解析，不进入运行时导出。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Set, Tuple

from .ast_nodes import FUNCTION_NODES, subscript_index
from .model import module_name_from_rel
from .protocols import ExternalSymbols
from .scope import Scope, build_scopes
from .source_ast import (
    ParsedSource,
    classify_overload_stubs,
    has_future_annotations,
    iter_stmt_assigned_names,
    resolve_script_sibling_module,
    root_module_heads,
    runtime_if_branches,
    type_checking_if_arm,
)

DEF = "def"
CLASS = "class"
MODULE = "module"
EXTERNAL = "external"
VAR = "var"
_FROM = "from"
_ALIAS = "alias"


@dataclass(frozen=True)
class Symbol:
    kind: str
    module: str
    name: str
    node: Optional[ast.AST] = None
    is_subscript: bool = False
    subscript_key: Optional[str] = None


@dataclass(frozen=True)
class _Binding:
    kind: str
    node: ast.AST
    target: str = ""
    attr: str = ""
    expr: Optional[ast.expr] = None
    env: Optional[Mapping[str, Tuple[_Binding, ...]]] = None


_BindingEnv = Dict[str, Tuple[_Binding, ...]]


class ModuleInfo:
    def __init__(self, rel: str, parsed: ParsedSource) -> None:
        self.rel = rel
        self.name = module_name_from_rel(rel)
        self.tree = parsed.tree
        self.tc_ifs = parsed.tc_ifs
        self.is_package = rel.endswith("/__init__.py") or rel == "__init__.py"
        self.has_future_annotations = has_future_annotations(parsed.tree)
        self.scopes: Dict[int, Scope] = build_scopes(parsed.tree)
        self.scope = self.scopes[id(parsed.tree)]
        self.type_checking_bindings: _BindingEnv = {}
        self.def_envs: Dict[int, Mapping[str, Tuple[_Binding, ...]]] = {}
        self.var_names: Set[str] = set()
        self._bind_counts: Dict[str, int] = {}
        self._deleted_globals: Set[str] = set()
        self.overload_stub_nodes: FrozenSet[int] = classify_overload_stubs(parsed.tree, parsed.tc_ifs)
        self.top_bindings: _BindingEnv = _collect_block(self, parsed.tree.body, {})
        self.mutated_globals: FrozenSet[str] = frozenset(
            {name for name, count in self._bind_counts.items() if count > 1} | self._deleted_globals
        )

    def import_base(self, node: ast.ImportFrom) -> str:
        """``from ... import`` 的绝对基模块名。"""
        if not node.level:
            return node.module or ""
        parts = self.name.split(".") if self.is_package else self.name.split(".")[:-1]
        base = parts[: len(parts) - node.level + 1]
        if node.module:
            base.extend(node.module.split("."))
        return ".".join(base)


class ModuleIndex:
    def __init__(self, modules: Iterable[ModuleInfo], repo_root: str) -> None:
        self.by_name: Dict[str, ModuleInfo] = {}
        self.by_rel: Dict[str, ModuleInfo] = {}
        self.packages: Set[str] = set()
        for info in modules:
            self.by_name[info.name] = info
            self.by_rel[info.rel] = info
            parts = info.name.split(".")
            self.packages.update(".".join(parts[:index]) for index in range(1, len(parts)))
        self.indexed_rels: FrozenSet[str] = frozenset(self.by_rel.keys())
        self.root_heads: FrozenSet[str] = root_module_heads(self.indexed_rels)
        self.externals = ExternalSymbols(repo_root, self.is_module)
        self._cache: Dict[Tuple[str, str, bool], Tuple[Symbol, ...]] = {}
        self._resolving: Set[Tuple[int, str, bool]] = set()

    def is_module(self, name: str) -> bool:
        return name in self.by_name or name in self.packages

    def resolve_import_target(self, importer_rel: str, dotted: str) -> str:
        """仓根未命中时，按 5 条件严格交集解析非包脚本目录同目录兄弟模块。"""
        if not importer_rel or self.is_module(dotted):
            return dotted
        sibling = resolve_script_sibling_module(importer_rel, dotted, self.indexed_rels, self.root_heads)
        return sibling if sibling is not None else dotted

    def module_symbols(self, module: str, name: str, *, allow_type_checking: bool = False) -> Tuple[Symbol, ...]:
        """模块 module 的全局名 name 最终指向的符号；顺序覆盖以最终导出为准，分支定义全部给出。"""
        key = (module, name, allow_type_checking)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        info = self.by_name.get(module)
        if info is None:
            submodule = f"{module}.{name}"
            result = (Symbol(MODULE, submodule, ""),) if self.is_module(submodule) else ()
            self._cache[key] = result
            return result
        result = self.resolve_in_env(info, info.top_bindings, name, allow_type_checking=allow_type_checking)
        self._cache[key] = result
        return result

    def resolve_in_env(
        self,
        info: ModuleInfo,
        env: Mapping[str, Tuple[_Binding, ...]],
        name: str,
        *,
        allow_type_checking: bool = False,
        allow_forward: bool = False,
    ) -> Tuple[Symbol, ...]:
        """在指定词法快照 env 中解析模块级名字 name；前向引用仅在定义点未绑定时回退模块终态导出。"""
        guard = (id(env), name, allow_type_checking)
        if guard in self._resolving:
            return ()
        self._resolving.add(guard)
        try:
            bindings: List[_Binding] = list(env.get(name, ()))
            if not bindings and allow_forward and env is not info.top_bindings:
                bindings.extend(info.top_bindings.get(name, ()))
            if allow_type_checking and not bindings:
                bindings.extend(info.type_checking_bindings.get(name, ()))
            elif allow_type_checking and env is info.top_bindings:
                for item in info.type_checking_bindings.get(name, ()):
                    if item not in bindings:
                        bindings.append(item)
            if not bindings:
                submodule = f"{info.name}.{name}"
                return (Symbol(MODULE, submodule, ""),) if self.is_module(submodule) else ()
            found: List[Symbol] = []
            for binding in bindings:
                found.extend(self._binding_symbols(info, name, binding, allow_type_checking))
            return tuple(dict.fromkeys(found))
        finally:
            self._resolving.discard(guard)

    def _binding_symbols(
        self, info: ModuleInfo, name: str, binding: _Binding, allow_type_checking: bool
    ) -> Tuple[Symbol, ...]:
        if binding.kind in (DEF, CLASS, VAR):
            return (Symbol(binding.kind, info.name, name, binding.node),)
        if binding.kind == MODULE:
            return self.imported_module(binding.target, importer_rel=info.rel)
        if binding.kind == _FROM:
            return self.imported_symbols(
                binding.target,
                binding.attr,
                allow_type_checking=allow_type_checking,
                importer_rel=info.rel if isinstance(binding.node, ast.ImportFrom) and binding.node.level == 0 else "",
            )
        if binding.kind == _ALIAS and binding.expr is not None and binding.env is not None:
            resolved = self._resolve_alias_expr(info, binding.env, binding.expr, allow_type_checking)
            return resolved if resolved else (Symbol(VAR, info.name, name, binding.node),)
        return ()

    def _resolve_alias_expr(
        self, info: ModuleInfo, env: Mapping[str, Tuple[_Binding, ...]], expr: ast.expr, allow_type_checking: bool
    ) -> Tuple[Symbol, ...]:
        if isinstance(expr, ast.IfExp):
            body_syms = self._resolve_alias_expr(info, env, expr.body, allow_type_checking)
            else_syms = self._resolve_alias_expr(info, env, expr.orelse, allow_type_checking)
            return tuple(dict.fromkeys((*body_syms, *else_syms)))
        if isinstance(expr, ast.Subscript):
            sub_key = ast.dump(subscript_index(expr), include_attributes=False)
            base_syms = self._resolve_alias_expr(info, env, expr.value, allow_type_checking)
            return tuple(
                Symbol(sym.kind, sym.module, sym.name, sym.node, is_subscript=True, subscript_key=sub_key)
                for sym in base_syms
            )
        if isinstance(expr, ast.Name):
            return self.resolve_in_env(info, env, expr.id, allow_type_checking=allow_type_checking)
        if isinstance(expr, ast.Attribute):
            found: List[Symbol] = []
            for sym in self._resolve_alias_expr(info, env, expr.value, allow_type_checking):
                if sym.kind == MODULE:
                    found.extend(self.module_symbols(sym.module, expr.attr, allow_type_checking=allow_type_checking))
                elif sym.kind == EXTERNAL:
                    attr_sym = self.externals.attribute(sym.module, expr.attr)
                    if attr_sym is not None:
                        found.append(Symbol(EXTERNAL, attr_sym, ""))
            return tuple(dict.fromkeys(found))
        return ()

    def imported_module(self, dotted: str, *, importer_rel: str = "") -> Tuple[Symbol, ...]:
        target = self.resolve_import_target(importer_rel, dotted)
        return (Symbol(MODULE, target, ""),) if self.is_module(target) else self._unindexed(dotted)

    def imported_symbols(
        self, base: str, attr: str, *, allow_type_checking: bool = False, importer_rel: str = ""
    ) -> Tuple[Symbol, ...]:
        target = self.resolve_import_target(importer_rel, base)
        if self.is_module(target):
            return self.module_symbols(target, attr, allow_type_checking=allow_type_checking)
        return self._unindexed(f"{base}.{attr}")

    def _unindexed(self, dotted: str) -> Tuple[Symbol, ...]:
        symbol = self.externals.symbol(dotted)
        return () if symbol is None else (Symbol(EXTERNAL, symbol, ""),)


def _merge_buckets(left: Tuple[_Binding, ...], right: Tuple[_Binding, ...]) -> Tuple[_Binding, ...]:
    if not left:
        return right
    if not right:
        return left
    merged = list(left)
    for item in right:
        if item not in merged:
            merged.append(item)
    return tuple(merged)


def _merge_envs(*envs: _BindingEnv) -> _BindingEnv:
    merged: _BindingEnv = {}
    for env in envs:
        for name, items in env.items():
            merged[name] = _merge_buckets(merged.get(name, ()), items)
    return merged


def _record_nested_def_envs(info: ModuleInfo, node: ast.AST, snapshot: Mapping[str, Tuple[_Binding, ...]]) -> None:
    """将顶层语句定义点快照挂到该语句内所有嵌套定义（函数、类、lambda），供定义点注解与基类解析共享。"""
    stack: List[ast.AST] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (*FUNCTION_NODES, ast.ClassDef, ast.Lambda)):
            info.def_envs[id(cur)] = snapshot
        stack.extend(ast.iter_child_nodes(cur))


def _collect_block(
    info: ModuleInfo,
    body: Iterable[ast.stmt],
    env: _BindingEnv,
    *,
    in_type_checking: bool = False,
) -> _BindingEnv:
    cur = env
    for node in body:
        cur = _collect_stmt(info, node, cur, in_type_checking=in_type_checking)
    return cur


def _alias_binding_value(node: ast.stmt) -> Optional[ast.expr]:
    value: Optional[ast.expr] = None
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        value = node.value
    elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
        value = node.value
    if isinstance(value, (ast.Name, ast.Attribute, ast.Subscript, ast.IfExp)):
        return value
    return None


def is_overload_stub(info: ModuleInfo, node: ast.AST) -> bool:
    """判断函数定义节点是否为静态确定的标准 ``typing.overload`` / ``typing_extensions.overload`` 存根。"""
    return id(node) in info.overload_stub_nodes


def _touch_global(info: ModuleInfo, name: str) -> None:
    info._bind_counts[name] = info._bind_counts.get(name, 0) + 1


def _collect_stmt(
    info: ModuleInfo,
    node: ast.stmt,
    env: _BindingEnv,
    *,
    in_type_checking: bool = False,
) -> _BindingEnv:
    if isinstance(node, FUNCTION_NODES):
        if not in_type_checking:
            snapshot = dict(env)
            _record_nested_def_envs(info, node, snapshot)
            if id(node) not in info.overload_stub_nodes:
                _touch_global(info, node.name)
                env[node.name] = (_Binding(DEF, node),)
        elif id(node) not in info.overload_stub_nodes:
            env[node.name] = (_Binding(DEF, node),)
        return env
    if isinstance(node, ast.ClassDef):
        if not in_type_checking:
            snapshot = dict(env)
            _record_nested_def_envs(info, node, snapshot)
            _touch_global(info, node.name)
        env[node.name] = (_Binding(CLASS, node),)
        return env
    if isinstance(node, ast.Import):
        for alias in node.names:
            bound = alias.asname or alias.name.split(".")[0]
            target = alias.name if alias.asname else bound
            if not in_type_checking:
                _touch_global(info, bound)
            env[bound] = (_Binding(MODULE, node, target),)
        return env
    if isinstance(node, ast.ImportFrom):
        base = info.import_base(node)
        for alias in node.names:
            if alias.name != "*":
                bound = alias.asname or alias.name
                if not in_type_checking:
                    _touch_global(info, bound)
                env[bound] = (_Binding(_FROM, node, base, alias.name),)
        return env
    if isinstance(node, ast.Delete):
        for target in node.targets:
            if isinstance(target, ast.Name):
                if not in_type_checking:
                    info._deleted_globals.add(target.id)
                env.pop(target.id, None)
        return env
    if isinstance(node, ast.If):
        return _collect_if(info, node, env, in_type_checking=in_type_checking)
    if isinstance(node, (ast.For, ast.AsyncFor)):
        before = dict(env)
        for name in iter_stmt_assigned_names(node):
            if not in_type_checking:
                info.var_names.add(name)
                _touch_global(info, name)
            env[name] = (_Binding(VAR, node),)
        after_body = _collect_block(info, node.body, env, in_type_checking=in_type_checking)
        merged = _merge_envs(before, after_body)
        return _collect_block(info, node.orelse, merged, in_type_checking=in_type_checking)
    if isinstance(node, ast.While):
        for name in iter_stmt_assigned_names(node):
            if not in_type_checking:
                info.var_names.add(name)
                _touch_global(info, name)
            env[name] = (_Binding(VAR, node),)
        before = dict(env)
        after_body = _collect_block(info, node.body, env, in_type_checking=in_type_checking)
        merged = _merge_envs(before, after_body)
        return _collect_block(info, node.orelse, merged, in_type_checking=in_type_checking)
    if isinstance(node, (ast.With, ast.AsyncWith)):
        for name in iter_stmt_assigned_names(node):
            if not in_type_checking:
                info.var_names.add(name)
                _touch_global(info, name)
            env[name] = (_Binding(VAR, node),)
        return _collect_block(info, node.body, env, in_type_checking=in_type_checking)
    if isinstance(node, ast.Try):
        return _collect_try(info, node, env, in_type_checking=in_type_checking)
    snapshot = dict(env)
    if not in_type_checking:
        _record_nested_def_envs(info, node, snapshot)
    alias_expr = _alias_binding_value(node)
    stored = iter_stmt_assigned_names(node)
    for name in stored:
        if not in_type_checking:
            info.var_names.add(name)
            _touch_global(info, name)
        if alias_expr is not None and len(stored) == 1:
            env[name] = (_Binding(_ALIAS, node, expr=alias_expr, env=snapshot),)
        else:
            env[name] = (_Binding(VAR, node),)
    return env


def _collect_if(
    info: ModuleInfo,
    node: ast.If,
    env: _BindingEnv,
    *,
    in_type_checking: bool = False,
) -> _BindingEnv:
    tc_arm = type_checking_if_arm(node, info.tc_ifs)
    if tc_arm is not None:
        tc_env = _collect_block(info, tc_arm, {}, in_type_checking=True)
        for name, items in tc_env.items():
            info.type_checking_bindings[name] = _merge_buckets(info.type_checking_bindings.get(name, ()), items)
        (run_arm,) = runtime_if_branches(node, info.tc_ifs)
        return _collect_block(info, run_arm, env, in_type_checking=in_type_checking)
    for name in iter_stmt_assigned_names(node):
        if not in_type_checking:
            info.var_names.add(name)
            _touch_global(info, name)
        env[name] = (_Binding(VAR, node),)
    after_body = _collect_block(info, node.body, dict(env), in_type_checking=in_type_checking)
    after_else = _collect_block(info, node.orelse, dict(env), in_type_checking=in_type_checking)
    return _merge_envs(after_body, after_else)


def _collect_try(
    info: ModuleInfo,
    node: ast.Try,
    env: _BindingEnv,
    *,
    in_type_checking: bool = False,
) -> _BindingEnv:
    before = dict(env)
    after_body = _collect_block(info, node.body, dict(env), in_type_checking=in_type_checking)
    handler_envs: List[_BindingEnv] = []
    for handler in node.handlers:
        h_env = _merge_envs(before, after_body)
        if handler.name:
            if not in_type_checking:
                info.var_names.add(handler.name)
            h_env[handler.name] = (_Binding(VAR, node),)
        handler_envs.append(_collect_block(info, handler.body, h_env, in_type_checking=in_type_checking))
    after_else = _collect_block(info, node.orelse, dict(after_body), in_type_checking=in_type_checking)
    merged = _merge_envs(after_else, *handler_envs)
    return _collect_block(info, node.finalbody, merged, in_type_checking=in_type_checking)
