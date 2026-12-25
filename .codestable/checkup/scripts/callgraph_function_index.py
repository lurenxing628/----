"""调用图函数/方法/嵌套 callable 的 AST 索引。纯标准库、Py3.8。"""

from __future__ import annotations

import ast
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Set

import callgraph_call_sites as _callsites

from tools.dead_code_usage.source_ast import classify_overload_stubs

FuncInfo = Dict[str, Any]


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
    stub_nodes: FrozenSet[int],
) -> List[FuncInfo]:
    functions: List[FuncInfo] = []
    for child in parent["body"].nested:
        if id(child) in stub_nodes:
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
        functions.extend(_nested_functions(info, tc_ifs, used_scopes, stub_nodes))
    return functions


def _module_functions(
    tree: ast.Module,
    rel: str,
    tc_ifs: Mapping[int, bool],
    used_scopes: Set[str],
    stub_nodes: FrozenSet[int],
) -> List[FuncInfo]:
    functions: List[FuncInfo] = []
    for node in _callsites.iter_runtime_stmts(tree.body, tc_ifs):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if id(node) in stub_nodes:
            continue
        scope = _unique_scope(node.name, node, used_scopes)
        info = _function_info(rel, node, node.name, None, tc_ifs, scope=scope, parent=None, nested=False)
        functions.append(info)
        functions.extend(_nested_functions(info, tc_ifs, used_scopes, stub_nodes))
    return functions


def _class_functions(
    tree: ast.Module,
    rel: str,
    tc_ifs: Mapping[int, bool],
    used_scopes: Set[str],
    stub_nodes: FrozenSet[int],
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
            if id(node) in stub_nodes:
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
            functions.extend(_nested_functions(info, tc_ifs, used_scopes, stub_nodes))
    return functions


def collect(tree: ast.Module, rel: str, tc_ifs: Mapping[int, bool]) -> List[FuncInfo]:
    stub_nodes = classify_overload_stubs(tree, tc_ifs)
    used_scopes: Set[str] = set()
    return _module_functions(tree, rel, tc_ifs, used_scopes, stub_nodes) + _class_functions(
        tree, rel, tc_ifs, used_scopes, stub_nodes
    )
