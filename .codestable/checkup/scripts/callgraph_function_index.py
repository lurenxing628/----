"""调用图函数/方法/嵌套 callable 的 AST 索引。纯标准库、Py3.8。"""

from __future__ import annotations

import ast
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

import callgraph_call_sites as _callsites

FuncInfo = Dict[str, Any]


_TYPING_MODS = frozenset({"typing", "typing_extensions"})


def _collect_overload_aliases(tree: ast.Module, tc_ifs: Mapping[int, bool]) -> Tuple[Set[str], Set[str]]:
    """收集模块顶层绑定到 ``typing.overload`` 的名字与绑定到 ``typing`` 模块的别名。"""
    overload_names: Set[str] = set()
    typing_mods: Set[str] = set()
    for stmt in _callsites.iter_runtime_stmts(tree.body, tc_ifs):
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".")[0]
                if alias.name in _TYPING_MODS:
                    typing_mods.add(bound)
                else:
                    typing_mods.discard(bound)
                    overload_names.discard(bound)
        elif isinstance(stmt, ast.ImportFrom):
            is_typing = stmt.level == 0 and (stmt.module or "") in _TYPING_MODS
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                if is_typing and alias.name == "overload":
                    overload_names.add(bound)
                else:
                    overload_names.discard(bound)
                    typing_mods.discard(bound)
    return overload_names, typing_mods


def _is_overload_stub(node: _callsites.CallableNode, overload_names: Set[str], typing_mods: Set[str]) -> bool:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    for dec in node.decorator_list:
        if isinstance(dec, ast.Name) and dec.id in overload_names:
            return True
        if (
            isinstance(dec, ast.Attribute)
            and dec.attr == "overload"
            and isinstance(dec.value, ast.Name)
            and dec.value.id in typing_mods
        ):
            return True
    return False


def _unique_scope(base_scope: str, node: _callsites.CallableNode, used_scopes: Set[str]) -> str:
    scope = base_scope
    if scope in used_scopes:
        scope = f"{base_scope}@{node.lineno}"
        if scope in used_scopes:
            scope = f"{base_scope}@{node.lineno}:{node.col_offset}"
    used_scopes.add(scope)
    return scope


def _function_info(
    rel: str,
    node: _callsites.CallableNode,
    name: str,
    cls: Optional[str],
    tc_ifs: Mapping[int, bool],
    *,
    scope: str,
    parent: Optional[str],
    nested: bool,
) -> FuncInfo:
    line = node.lineno
    assert node.end_lineno is not None
    end = node.end_lineno
    return {
        "qual": f"{rel}::{scope}",
        "rel": rel,
        "line": line,
        "end": end,
        "cls": cls,
        "name": name,
        "scope": scope,
        "parent": parent,
        "nested": nested,
        "node": node,
        "body": _callsites.RuntimeBody(node, tc_ifs),
    }


def _callable_label(node: _callsites.CallableNode) -> str:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return node.name
    return f"<lambda>@{node.lineno}:{node.col_offset}"


def _nested_functions(
    parent: FuncInfo,
    tc_ifs: Mapping[int, bool],
    used_scopes: Set[str],
    overload_names: Set[str],
    typing_mods: Set[str],
) -> List[FuncInfo]:
    functions: List[FuncInfo] = []
    for child in parent["body"].nested:
        if _is_overload_stub(child, overload_names, typing_mods):
            continue
        label = _callable_label(child)
        scope = _unique_scope(f"{parent['scope']}.<locals>.{label}", child, used_scopes)
        info = _function_info(
            parent["rel"],
            child,
            label,
            parent["cls"],
            tc_ifs,
            scope=scope,
            parent=parent["qual"],
            nested=True,
        )
        functions.append(info)
        functions.extend(_nested_functions(info, tc_ifs, used_scopes, overload_names, typing_mods))
    return functions


def _module_functions(
    tree: ast.Module,
    rel: str,
    tc_ifs: Mapping[int, bool],
    used_scopes: Set[str],
    overload_names: Set[str],
    typing_mods: Set[str],
) -> List[FuncInfo]:
    functions: List[FuncInfo] = []
    for node in _callsites.iter_runtime_stmts(tree.body, tc_ifs):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if _is_overload_stub(node, overload_names, typing_mods):
            continue
        scope = _unique_scope(node.name, node, used_scopes)
        info = _function_info(rel, node, node.name, None, tc_ifs, scope=scope, parent=None, nested=False)
        functions.append(info)
        functions.extend(_nested_functions(info, tc_ifs, used_scopes, overload_names, typing_mods))
    return functions


def _class_functions(
    tree: ast.Module,
    rel: str,
    tc_ifs: Mapping[int, bool],
    used_scopes: Set[str],
    overload_names: Set[str],
    typing_mods: Set[str],
) -> List[FuncInfo]:
    functions: List[FuncInfo] = []
    class_labels = _callsites.collect_class_labels(tree, tc_ifs)
    for class_node in _callsites.iter_runtime_stmts(tree.body, tc_ifs):
        if not isinstance(class_node, ast.ClassDef):
            continue
        cls_label = class_labels[id(class_node)]
        for node in _callsites.iter_runtime_stmts(class_node.body, tc_ifs):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if _is_overload_stub(node, overload_names, typing_mods):
                continue
            scope = _unique_scope(f"{cls_label}.{node.name}", node, used_scopes)
            info = _function_info(
                rel,
                node,
                node.name,
                cls_label,
                tc_ifs,
                scope=scope,
                parent=None,
                nested=False,
            )
            functions.append(info)
            functions.extend(_nested_functions(info, tc_ifs, used_scopes, overload_names, typing_mods))
    return functions


def collect(tree: ast.Module, rel: str, tc_ifs: Mapping[int, bool]) -> List[FuncInfo]:
    used_scopes: Set[str] = set()
    overload_names, typing_mods = _collect_overload_aliases(tree, tc_ifs)
    return _module_functions(tree, rel, tc_ifs, used_scopes, overload_names, typing_mods) + _class_functions(
        tree, rel, tc_ifs, used_scopes, overload_names, typing_mods
    )
