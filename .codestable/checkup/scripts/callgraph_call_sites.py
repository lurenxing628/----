"""调用图 AST 调用点提取。

属性调用保留完整接收者文本和行号，避免在边消解前把 ``self.repo.get()``、
``repo.get()`` 和 ``self.get()`` 都压成同一个 ``get``。纯标准库、Py3.8。
"""
from __future__ import annotations

import ast
from typing import Iterable, Iterator, List, Set, Tuple

BareCalls = Set[str]
AttrCalls = Set[Tuple[str, str, int]]
ModuleAttrCalls = Set[Tuple[str, str, int]]


def receiver_text(node: ast.AST) -> str:
    """返回保守、稳定的接收者表达；不猜无法静态识别的运行时对象。"""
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


def walk_runtime_body(fnode: ast.AST) -> Iterator[ast.AST]:
    """遍历当前 callable 的运行体，但不把嵌套 callable/class 的执行体算给外层。"""
    if isinstance(fnode, ast.Lambda):
        body = [fnode.body]
    else:
        body = list(getattr(fnode, "body", []))
    stack: List[ast.AST] = list(reversed(body))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(node))))


class RuntimeBody:
    """只走一次 AST，跨函数类型传播各轮按原顺序使用所需的节点。"""

    def __init__(self, fnode: ast.AST) -> None:
        self.calls: List[ast.Call] = []
        self.bindings: List[ast.AST] = []
        self.returns: List[ast.expr] = []
        self.imports: List[ast.AST] = []
        self.nested: List[ast.AST] = []
        self.attributes: List[ast.Attribute] = []
        self.identifiers: Set[str] = set()
        self.stores: Set[str] = set()
        self.references: Set[str] = set()
        for node in walk_runtime_body(fnode):
            if isinstance(node, ast.Name):
                self.identifiers.add(node.id)
                if isinstance(node.ctx, ast.Store):
                    self.stores.add(node.id)
            elif isinstance(node, ast.Attribute):
                self.identifiers.add(node.attr)
                if isinstance(node.ctx, ast.Load):
                    self.attributes.append(node)
            elif isinstance(node, ast.Call):
                self.calls.append(node)
                self._remember_names(node.args)
                self._remember_names(k.value for k in node.keywords)
            elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                self._remember_names(node.elts)
            elif isinstance(node, ast.Dict):
                self._remember_names(node.values)
            elif isinstance(node, (ast.stmt, ast.Lambda, ast.ExceptHandler)):
                self._binding_or_definition(node)

    def _remember_names(self, values: Iterable[ast.expr]) -> None:
        self.references.update(value.id for value in values if isinstance(value, ast.Name))

    def _binding_or_definition(self, node: ast.AST) -> None:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.With, ast.AsyncWith)):
            self.bindings.append(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            self.imports.append(node)
        elif isinstance(node, ast.Return) and node.value is not None:
            self.returns.append(node.value)
            if isinstance(node.value, ast.Name):
                self.references.add(node.value.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            self.nested.append(node)
            if not isinstance(node, ast.Lambda) and node.decorator_list:
                self.references.add(node.name)
        elif isinstance(node, ast.ExceptHandler) and isinstance(node.name, str):
            self.stores.add(node.name)


def collect_calls(body: RuntimeBody) -> Tuple[BareCalls, AttrCalls, Set[str], ModuleAttrCalls]:
    """收集调用；属性调用以 ``(完整接收者, 方法名, 行号)`` 保存。"""
    bare: BareCalls = set()
    attr: AttrCalls = set()
    dynamic: Set[str] = set()
    module_attr: ModuleAttrCalls = set()
    for node in body.calls:
        name, kind = call_name(node.func)
        if not name:
            continue
        if kind == "bare":
            bare.add(name)
        else:
            line = int(getattr(node, "lineno", 0) or 0)
            receiver = receiver_text(node.func.value)  # type: ignore[union-attr]
            attr.add((receiver, name, line))
            if isinstance(node.func.value, ast.Name):  # type: ignore[union-attr]
                module_attr.add((node.func.value.id, name, line))  # type: ignore[union-attr]
        if name in ("getattr", "__import__", "import_module"):
            dynamic.add(name)
    return bare, attr, dynamic, module_attr
