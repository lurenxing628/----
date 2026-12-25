"""类型注解 → 抽象值：仓库类给实例，仓库外的类给 ``ExternalInst``，typing 的容器、元组、Optional/Union、Type、
Callable 给对应结构。

注解里的名字按静态符号解析（含 ``TYPE_CHECKING`` 块内导入与内置名），字符串前向引用只按当前类型槽解一层，
跳过 ``Literal[...]`` 的值内容，并在最小解析边界捕获 ``(SyntaxError, ValueError)`` 返回空集。
"""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Callable, List, Optional

from .ast_nodes import subscript_index
from .imports import CLASS, EXTERNAL
from .scope import Scope
from .values import EMPTY, CallableT, ClassObj, Inst, MapT, SeqT, Tup, Values, external_instance, join

if TYPE_CHECKING:
    from .imports import ModuleInfo
    from .program import Program

_TYPING_MODULES = ("typing.", "typing_extensions.", "collections.abc.", "collections.", "builtins.", "dataclasses.")
_SEQUENCES = frozenset(
    {
        "List",
        "list",
        "Sequence",
        "MutableSequence",
        "Iterable",
        "Iterator",
        "Collection",
        "Set",
        "set",
        "FrozenSet",
        "frozenset",
        "AbstractSet",
        "MutableSet",
        "Deque",
        "deque",
        "Generator",
        "AsyncIterator",
        "AsyncIterable",
        "AsyncGenerator",
        "Reversible",
        "KeysView",
        "ValuesView",
    }
)
_MAPPINGS = frozenset(
    {"Dict", "dict", "Mapping", "MutableMapping", "DefaultDict", "defaultdict", "OrderedDict", "ChainMap"}
)
_FIRST_ARGUMENT = frozenset({"Optional", "ClassVar", "Final", "Annotated", "InitVar"})


def _parse_eval(text: str) -> Optional[ast.expr]:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return ast.parse(stripped, mode="eval").body
    except (SyntaxError, ValueError):
        return None


def annotation_values(
    program: Program,
    scope: Scope,
    module: ModuleInfo,
    node: Optional[ast.AST],
    *,
    allow_string: bool = True,
    def_node: Optional[ast.AST] = None,
    allow_forward: bool = False,
    dynamic_eval: Optional[Callable[[ast.AST], Values]] = None,
) -> Values:
    if node is None:
        return EMPTY
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        if not allow_string:
            return EMPTY
        parsed = _parse_eval(node.value)
        if parsed is None:
            return EMPTY
        return annotation_values(
            program, scope, module, parsed, allow_string=False, def_node=def_node, allow_forward=True
        )
    if isinstance(node, ast.Tuple):
        return frozenset(
            {
                Tup(
                    tuple(
                        annotation_values(
                            program,
                            scope,
                            module,
                            elt,
                            allow_string=True,
                            def_node=def_node,
                            allow_forward=allow_forward,
                            dynamic_eval=dynamic_eval,
                        )
                        for elt in node.elts
                    )
                )
            }
        )
    if isinstance(node, (ast.Name, ast.Attribute)):
        if dynamic_eval is not None:
            return dynamic_eval(node)
        symbols = program.static_expr(
            scope,
            module,
            node,
            allow_type_checking=True,
            def_node=def_node,
            allow_forward=allow_forward,
        )
        return join(*(_class_instances(program, symbol) for symbol in symbols))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return join(
            annotation_values(
                program,
                scope,
                module,
                node.left,
                allow_string=True,
                def_node=def_node,
                allow_forward=allow_forward,
                dynamic_eval=dynamic_eval,
            ),
            annotation_values(
                program,
                scope,
                module,
                node.right,
                allow_string=True,
                def_node=def_node,
                allow_forward=allow_forward,
                dynamic_eval=dynamic_eval,
            ),
        )
    if isinstance(node, ast.Subscript):
        return _subscript_values(
            program,
            scope,
            module,
            node,
            def_node=def_node,
            allow_forward=allow_forward,
            dynamic_eval=dynamic_eval,
        )
    return EMPTY


def type_comment_values(
    program: Program,
    scope: Scope,
    module: ModuleInfo,
    comment: str,
    *,
    def_node: Optional[ast.AST] = None,
) -> Values:
    parsed = _parse_eval(comment)
    return (
        EMPTY
        if parsed is None
        else annotation_values(program, scope, module, parsed, allow_string=True, def_node=def_node, allow_forward=True)
    )


def function_type_comment(comment: str) -> Optional[ast.FunctionType]:
    try:
        tree = ast.parse(comment, mode="func_type")
    except (SyntaxError, ValueError):
        return None
    return tree if isinstance(tree, ast.FunctionType) else None


def _class_instances(program: Program, symbol) -> Values:
    if symbol.kind == CLASS:
        cls = program.class_by_node.get(id(symbol.node))
        return frozenset({Inst(cls.cid)}) if cls is not None else EMPTY
    if symbol.kind == EXTERNAL:
        return external_instance(program.index.externals, symbol.module)
    return EMPTY


def _generic_kind(
    program: Program,
    scope: Scope,
    module: ModuleInfo,
    head: ast.AST,
    *,
    def_node: Optional[ast.AST] = None,
    allow_forward: bool = False,
) -> Optional[str]:
    for symbol in program.static_expr(
        scope, module, head, allow_type_checking=True, def_node=def_node, allow_forward=allow_forward
    ):
        if symbol.kind == EXTERNAL and symbol.module.startswith(_TYPING_MODULES):
            return symbol.module.rpartition(".")[2]
    return None


def _subscript_values(
    program: Program,
    scope: Scope,
    module: ModuleInfo,
    node: ast.Subscript,
    *,
    def_node: Optional[ast.AST] = None,
    allow_forward: bool = False,
    dynamic_eval: Optional[Callable[[ast.AST], Values]] = None,
) -> Values:
    inner = subscript_index(node)
    args: List[ast.AST] = list(inner.elts) if isinstance(inner, ast.Tuple) else [inner]
    kind = _generic_kind(program, scope, module, node.value, def_node=def_node, allow_forward=allow_forward)
    if kind is None:
        return annotation_values(
            program,
            scope,
            module,
            node.value,
            allow_string=False,
            def_node=def_node,
            allow_forward=allow_forward,
            dynamic_eval=dynamic_eval,
        )
    if kind == "Literal" or not args:
        return EMPTY

    def values(arg: ast.AST) -> Values:
        return annotation_values(
            program,
            scope,
            module,
            arg,
            allow_string=True,
            def_node=def_node,
            allow_forward=allow_forward,
            dynamic_eval=dynamic_eval,
        )

    if kind in _FIRST_ARGUMENT:
        return values(args[0])
    if kind == "Union":
        return join(*(values(arg) for arg in args))
    if kind in ("Tuple", "tuple"):
        if len(args) == 2 and isinstance(args[1], ast.Constant) and args[1].value is Ellipsis:
            return frozenset({SeqT(values(args[0]))})
        return frozenset({Tup(tuple(values(arg) for arg in args))})
    if kind in _SEQUENCES:
        return frozenset({SeqT(values(args[0]))})
    if kind in _MAPPINGS and len(args) == 2:
        return frozenset({MapT(values(args[0]), values(args[1]))})
    if kind in ("Type", "type"):
        return frozenset(ClassObj(value.cls) for value in values(args[0]) if isinstance(value, Inst))
    if kind == "Callable" and len(args) == 2:
        return frozenset({CallableT(values(args[1]))})
    return EMPTY
