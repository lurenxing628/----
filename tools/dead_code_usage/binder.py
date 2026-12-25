"""实参绑定器基础结构：真实来源、签名、公开 ``Binding`` 与直接 AST 绑定。

零内部模块依赖，供 ``protocols``、``values``、``model``、``call_bind`` 与 ``scan_constant_arguments`` 共用。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Dict, Optional, Sequence, Tuple


@dataclass(frozen=True)
class ArgSource:
    """实参的真实源码来源：用于延迟 ``typing.cast`` 解析和恒定实参真实源码展示。"""

    rel: str
    scope_id: int
    expr: ast.expr


@dataclass(frozen=True)
class ArgOrigin:
    """绑定到一个形参上的实参真实来源集合与是否包含合成/无源码值。"""

    sources: Tuple[ArgSource, ...]
    has_synthetic: bool = False


@dataclass(frozen=True)
class Signature:
    positional: Tuple[str, ...]
    posonly_count: int
    vararg: Optional[str]
    kwonly: Tuple[str, ...]
    kwarg: Optional[str]
    defaults: Dict[str, ast.expr]
    exact: bool


@dataclass(frozen=True)
class Binding:
    decidable: bool
    receiver: Optional[str]
    arguments: Tuple[Tuple[str, ArgOrigin], ...]
    defaulted: Tuple[str, ...]
    var_positional: Tuple[ArgOrigin, ...]
    var_keyword: Tuple[Tuple[str, ArgOrigin], ...]


def signature_of(args: ast.arguments, *, exact: bool) -> Signature:
    positional_args = [*args.posonlyargs, *args.args]
    defaults: Dict[str, ast.expr] = {}
    for arg, default in zip(positional_args[len(positional_args) - len(args.defaults) :], args.defaults):
        defaults[arg.arg] = default
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        if default is not None:
            defaults[arg.arg] = default
    return Signature(
        positional=tuple(arg.arg for arg in positional_args),
        posonly_count=len(args.posonlyargs),
        vararg=args.vararg.arg if args.vararg is not None else None,
        kwonly=tuple(arg.arg for arg in args.kwonlyargs),
        kwarg=args.kwarg.arg if args.kwarg is not None else None,
        defaults=defaults,
        exact=exact,
    )


@dataclass(frozen=True)
class FieldSpec:
    """dataclass / NamedTuple 字段定型规格，统一 ``field()``、``default_factory`` 与 ``InitVar`` 语义。"""

    name: str
    init: bool
    is_initvar: bool
    default_expr: Optional[ast.expr]
    factory_expr: Optional[ast.expr]
    owner: str

    @property
    def has_default(self) -> bool:
        return self.default_expr is not None or self.factory_expr is not None


def field_signature(fields: Sequence[FieldSpec]) -> Signature:
    """dataclass / NamedTuple 生成的构造签名：第一个形参是绑定的 self/cls，其后按可初始化字段顺序。"""
    defaults = {
        spec.name: (spec.default_expr if spec.default_expr is not None else spec.factory_expr)
        for spec in fields
        if spec.has_default and (spec.default_expr is not None or spec.factory_expr is not None)
    }
    return Signature(
        positional=("self", *(spec.name for spec in fields)),
        posonly_count=0,
        vararg=None,
        kwonly=(),
        kwarg=None,
        defaults={k: v for k, v in defaults.items() if v is not None},
        exact=True,
    )
