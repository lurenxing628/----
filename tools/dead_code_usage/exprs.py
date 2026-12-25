"""表达式求值：名字、属性、下标（含泛型类下标）、短路控制流、字面量、推导式与 lambda。调用见 calls.py。"""

from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING, Callable, Dict, List, Optional

from . import calls
from .ast_nodes import constant_int, subscript_index
from .call_bind import expand_pos_variants
from .frames import Frame, Snapshot
from .model import PROTOCOL
from .program import CLASSMETHOD, EXTERNAL_MEMBER, METHOD, STATIC
from .protocols import (
    BINARY_OPERATORS,
    COMPARE_OPERATORS,
    FORMAT,
    PERCENT_CONVERSIONS,
    REPR,
    SUBSCRIPT_MEMBERS,
    TO_STR,
    TRUTH,
    UNARY_OPERATORS,
    Chain,
)
from .values import (
    EMPTY,
    NONE_VAL,
    ClassObj,
    ExternalInst,
    Func,
    Inst,
    MapT,
    SeqT,
    Site,
    Tup,
    Value,
    Values,
    join,
    keymap_from_unknown,
)

if TYPE_CHECKING:
    from .walker import Walker

Handler = Callable[["Walker", ast.AST, bool], Values]
_CONVERSIONS = {ord("s"): TO_STR, ord("r"): REPR, ord("a"): REPR, -1: FORMAT}
_PERCENT_SPEC = re.compile(
    r"%(?:\((?P<key>[^)]*)\))?[-#0 +]*(?P<width>\*|\d*)(?:\.(?P<precision>\*|\d*))?[hlL]?(?P<conversion>.)",
    re.S,
)


def _name(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Name)
    return w.load_name(node.id, node, callee)


def _attribute(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Attribute)
    return w.attribute_load(w.ev(node.value), node.attr, node, callee)


def _subscript(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Subscript)
    receivers = w.ev(node.value)
    index = subscript_index(node)
    return subscript_load(w, receivers, index, w.ev(index), node)


def subscript_load(w: Walker, receivers: Values, index: ast.AST, key: Values, node: ast.AST) -> Values:
    """``receivers[index]``：实例调 ``__getitem__``；泛型类下标调 ``__class_getitem__`` 或保 ``ClassObj``；容器按种类取元素。"""
    found: List[Values] = [w.protocol(receivers, (SUBSCRIPT_MEMBERS[ast.Load],), node, (key,))]
    calls.hash_keys(w, receivers, key, node)
    sliced = isinstance(index, ast.Slice)
    ckey = calls.constant_key(index)
    for value in receivers:
        if isinstance(value, ClassObj):
            cg_members = w.program.resolve_members(value.cls, "__class_getitem__")
            in_repo_cg = [m for m in cg_members if m.kind in (METHOD, STATIC, CLASSMETHOD) and m.function is not None]
            if in_repo_cg:
                for member in in_repo_cg:
                    assert member.function is not None
                    recv = None if member.kind == STATIC else value
                    found.append(w.call_member(PROTOCOL, member.function, recv, node, (key,), "__class_getitem__"))
            elif "typing.Generic" in w.program.all_mro_owners(value.cls) or any(
                m.kind == EXTERNAL_MEMBER for m in cg_members
            ):
                found.append(frozenset({value}))
        elif calls.is_dict_site(value):
            assert isinstance(value, Site)
            found.append(calls.dict_read(w, value, ckey))
        elif isinstance(value, Site):
            found.append(frozenset({value}) if sliced else w.solver.read(("elems", value)))
        elif isinstance(value, SeqT):
            found.append(frozenset({value}) if sliced else value.elems)
        elif isinstance(value, MapT):
            found.append(value.values)
        elif isinstance(value, Tup):
            position = constant_int(index)
            if sliced:
                found.append(frozenset({SeqT(join(*value.items))}))
            elif position is not None and -len(value.items) <= position < len(value.items):
                found.append(value.items[position])
            else:
                found.append(join(*value.items))
    return join(*found)


def _call(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Call)
    return calls.evaluate_call(w, node)


def _bin_op(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.BinOp)
    left = w.ev(node.left)
    right = w.ev(node.right)
    if isinstance(node.op, ast.Mod):
        if isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
            _percent_format(w, node.left.value, right, node)
            return EMPTY
        if not isinstance(node.left, ast.Constant) and _may_be_text(w, left):
            _percent_format(w, None, right, node)
    return binary_value(w, left, right, node.op, (BINARY_OPERATORS[type(node.op)][0],), node)


def binary_value(w: Walker, left: Values, right: Values, operator: ast.operator, chain: Chain, node: ast.AST) -> Values:
    result = w.binary(left, chain, right, BINARY_OPERATORS[type(operator)][1], node)
    if isinstance(operator, ast.Add):
        sequences = [value for value in left | right if isinstance(value, (Site, SeqT, Tup))]
        if sequences:
            result = join(result, frozenset({SeqT(join(*(w.elements(value) for value in sequences)))}))
    return result


def _may_be_text(w: Walker, values: Values) -> bool:
    real = values - {NONE_VAL}
    return not real or any(
        isinstance(value, ExternalInst) and "builtins.str" in w.program.index.externals.mro(value.symbol)
        for value in real
    )


def _percent_format(w: Walker, template: Optional[str], operands: Values, node: ast.AST) -> None:
    if template is None:
        items = join(*(_format_items(value) for value in operands))
        for chain in dict.fromkeys(PERCENT_CONVERSIONS.values()):
            w.protocol(items, chain, node)
        return
    specs = [match for match in _PERCENT_SPEC.finditer(template) if match.group("conversion") != "%"]
    if any(match.group("key") is not None for match in specs):
        for match in specs:
            chain = PERCENT_CONVERSIONS.get(match.group("conversion"))
            if chain is not None:
                w.protocol(_mapped(w, operands, match.group("key"), node), chain, node)
        return
    slots: List[Optional[Chain]] = []
    for match in specs:
        slots.extend(None for part in ("width", "precision") if match.group(part) == "*")
        slots.append(PERCENT_CONVERSIONS.get(match.group("conversion")))
    for value in operands:
        if isinstance(value, Tup):
            pairs = list(zip(slots, value.items))
        elif isinstance(value, SeqT):
            pairs = [(slot, value.elems) for slot in slots]
        else:
            pairs = [(slots[0], frozenset({value}))] if slots else []
        for chain, items in pairs:
            if chain is not None:
                w.protocol(items, chain, node)


def _format_items(value: Value) -> Values:
    if isinstance(value, Tup):
        return join(*value.items)
    if isinstance(value, SeqT):
        return value.elems
    return frozenset({value})


def _mapped(w: Walker, operands: Values, key: str, node: ast.AST) -> Values:
    found: List[Values] = []
    for value in operands:
        if calls.is_dict_site(value):
            assert isinstance(value, Site)
            found.append(calls.dict_read(w, value, key))
        elif isinstance(value, MapT):
            found.append(value.values)
        elif isinstance(value, Inst):
            found.append(w.protocol(frozenset({value}), (SUBSCRIPT_MEMBERS[ast.Load],), node, (EMPTY,)))
    return join(*found)


def _unary_op(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.UnaryOp)
    result = w.protocol(w.ev(node.operand), UNARY_OPERATORS[type(node.op)], node)
    return EMPTY if isinstance(node.op, ast.Not) else result


def _expr_may_mutate(node: ast.AST, *, has_dicts: bool, has_nonlocal_targets: bool) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.NamedExpr):
            return True
        if has_dicts and isinstance(child, (ast.Call, ast.Dict, ast.DictComp)):
            return True
        if has_nonlocal_targets and isinstance(child, ast.Call):
            return True
    return False


def _bool_op(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.BoolOp)
    has_dicts = bool(w.dicts)
    has_nl = w.has_nonlocal_targets()
    if not any(_expr_may_mutate(expr, has_dicts=has_dicts, has_nonlocal_targets=has_nl) for expr in node.values[1:]):
        operands = [w.ev(expr) for expr in node.values]
        for val in operands[:-1]:
            w.protocol(val, TRUTH, node)
        return join(*operands)
    operands = []
    snaps: List[Snapshot] = []
    last = len(node.values) - 1
    for idx, expr in enumerate(node.values):
        val = w.ev(expr)
        operands.append(val)
        if idx < last:
            w.protocol(val, TRUTH, node)
            snaps.append(w.snapshot())
    snaps.append(w.snapshot())
    w.apply_merged(*snaps)
    return join(*operands)


def _compare(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Compare)
    left = w.ev(node.left)
    for operator, comparator in zip(node.ops, node.comparators):
        right = w.ev(comparator)
        if isinstance(operator, (ast.In, ast.NotIn)):
            w.contains(right, left, node)
        elif type(operator) in COMPARE_OPERATORS:
            w.compare(left, type(operator), right, node)
        left = right
    return EMPTY


def _if_exp(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.IfExp)
    w.protocol(w.ev(node.test), TRUTH, node)
    has_dicts = bool(w.dicts)
    has_nl = w.has_nonlocal_targets()
    if not _expr_may_mutate(node.body, has_dicts=has_dicts, has_nonlocal_targets=has_nl) and not _expr_may_mutate(
        node.orelse, has_dicts=has_dicts, has_nonlocal_targets=has_nl
    ):
        return join(w.ev(node.body, callee), w.ev(node.orelse, callee))
    before = w.snapshot()
    body_val = w.ev(node.body, callee)
    after_body = w.snapshot()
    w.restore(before)
    else_val = w.ev(node.orelse, callee)
    w.apply_merged(after_body, w.snapshot())
    return join(body_val, else_val)


def _joined_str(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.JoinedStr)
    for part in node.values:
        if isinstance(part, ast.FormattedValue):
            w.protocol(w.ev(part.value), _CONVERSIONS[part.conversion], part)
            if part.format_spec is not None:
                w.ev(part.format_spec)
    return EMPTY


def _sequence_items(w: Walker, elts: List[ast.expr]) -> Values:
    found = []
    for element in elts:
        if isinstance(element, ast.Starred):
            found.append(w.iterate(w.ev(element.value), element))
        else:
            found.append(w.ev(element))
    return join(*found)


def _list(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, (ast.List, ast.Set))
    site = calls.new_container(w, node, "set" if isinstance(node, ast.Set) else "list")
    items = _sequence_items(w, node.elts)
    has_non_empty = any(not isinstance(e, ast.Starred) for e in node.elts) or bool(items)
    calls.add_elements(w, site, items, node, mark_non_empty=has_non_empty)
    return frozenset({site})


def _tuple(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Tuple)
    pos_items = calls.eval_pos_items(w, node.elts)
    variants = expand_pos_variants(pos_items)
    if variants is None:
        return frozenset({SeqT(join(*(item.slot.values for item in pos_items)))})
    if not variants:
        return EMPTY
    return frozenset(Tup(tuple(slot.values for slot in row), row) for row in variants)


def _dict(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Dict)
    site = calls.new_container(w, node, "dict")
    calls.init_dict_literal(w, site, node)
    return frozenset({site})


def _comprehension(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp))
    iterable = w.ev(node.generators[0].iter)
    w.frames.append(Frame(w.module.scopes[id(node)], w.frame.source_qual, function=None))
    w.loop_depth += 1
    for index, generator in enumerate(node.generators):
        if index:
            iterable = w.ev(generator.iter)
        w.bind(generator.target, w.iterate(iterable, generator.iter))
        for condition in generator.ifs:
            w.protocol(w.ev(condition), TRUTH, condition)
    if isinstance(node, ast.DictComp):
        keys, values = w.ev(node.key), w.ev(node.value)
        w.write_closure_exit(w.frame)
        w.mark_escaped_values(keys)
        w.mark_escaped_values(values)
        w.frames.pop()
        w.loop_depth -= 1
        site = calls.new_container(w, node, "dict")
        calls.init_dict_site(w, site, keymap_from_unknown(values), keys)
        calls.hash_keys(w, (site,), keys, node)
        return frozenset({site})
    element = w.ev(node.elt)
    w.write_closure_exit(w.frame)
    w.mark_escaped_values(element)
    w.frames.pop()
    w.loop_depth -= 1
    if isinstance(node, ast.GeneratorExp):
        return frozenset({SeqT(element)})
    site = calls.new_container(w, node, "set" if isinstance(node, ast.SetComp) else "list")
    calls.add_elements(w, site, element, node, mark_non_empty=True)
    return frozenset({site})


def _lambda(w: Walker, node: ast.AST, callee: bool) -> Values:
    """lambda 默认值在定义点求值，函数体作为独立单元在真实调用点或逃逸出口求解。"""
    assert isinstance(node, ast.Lambda)
    function = w.program.functions[id(node)]
    calls.write_defaults(w, function)
    return frozenset({Func(function.qual)})


def _named_expr(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.NamedExpr)
    values = w.ev(node.value)
    w.parents.append(node.target)
    w.bind_name(node.target.id, values, node.target, param_aliases=w.expr_param_aliases(node.value))
    w.propagate_sync_slots(node.target, w.expr_sync_slots(node.value))
    w.parents.pop()
    w.record_except_point()
    if w.with_raise_acc_stack:
        w.flush_may_raise_snapshot()
    return values


def _await(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Await)
    return w.ev(node.value)


def _yield(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, (ast.Yield, ast.YieldFrom))
    if node.value is not None:
        values = w.ev(node.value)
        calls.publish_dict_sites(w, values)
        w.mark_escaped_values(values)
        w.yields.append(w.iterate(values, node) if isinstance(node, ast.YieldFrom) else values)
    w.write_closure_exit()
    return EMPTY


def _starred(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Starred)
    return w.iterate(w.ev(node.value), node)


def _constant(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Constant)
    return frozenset({NONE_VAL}) if node.value is None else EMPTY


EXPRESSIONS: Dict[type, Handler] = {
    ast.Name: _name,
    ast.Attribute: _attribute,
    ast.Subscript: _subscript,
    ast.Call: _call,
    ast.BinOp: _bin_op,
    ast.UnaryOp: _unary_op,
    ast.BoolOp: _bool_op,
    ast.Compare: _compare,
    ast.IfExp: _if_exp,
    ast.JoinedStr: _joined_str,
    ast.List: _list,
    ast.Set: _list,
    ast.Tuple: _tuple,
    ast.Dict: _dict,
    ast.ListComp: _comprehension,
    ast.SetComp: _comprehension,
    ast.DictComp: _comprehension,
    ast.GeneratorExp: _comprehension,
    ast.Lambda: _lambda,
    ast.NamedExpr: _named_expr,
    ast.Await: _await,
    ast.Yield: _yield,
    ast.YieldFrom: _yield,
    ast.Starred: _starred,
    ast.Constant: _constant,
}
