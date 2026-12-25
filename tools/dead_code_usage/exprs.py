"""表达式求值：名字、属性、下标（含泛型类下标）、短路控制流、字面量、推导式与 lambda。调用见 calls.py。"""

from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING, Callable, Dict, FrozenSet, List, Optional, Set, Tuple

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
    SLOT_BOTTOM,
    ClassObj,
    ExternalInst,
    Func,
    Inst,
    LazyIter,
    MapT,
    SeqT,
    Site,
    SyncSlot,
    Tup,
    Value,
    Values,
    join,
    keymap_from_unknown,
    slot_present,
)

if TYPE_CHECKING:
    from .walker import Walker

Handler = Callable[["Walker", ast.AST, bool], Values]
SyncHandler = Callable[["Walker", ast.AST, bool], Tuple[Values, FrozenSet[SyncSlot]]]
_EMPTY_SLOTS: FrozenSet[SyncSlot] = frozenset()
_CONVERSIONS = {ord("s"): TO_STR, ord("r"): REPR, ord("a"): REPR, -1: FORMAT}
_PERCENT_SPEC = re.compile(
    r"%(?:\((?P<key>[^)]*)\))?[-#0 +]*(?P<width>\*|\d*)(?:\.(?P<precision>\*|\d*))?[hlL]?(?P<conversion>.)",
    re.S,
)


def _name_sync(w: Walker, node: ast.AST, callee: bool) -> Tuple[Values, FrozenSet[SyncSlot]]:
    assert isinstance(node, ast.Name)
    return w.load_name(node.id, node, callee), w.name_sync_slots(node.id)


def _attribute_sync(w: Walker, node: ast.AST, callee: bool) -> Tuple[Values, FrozenSet[SyncSlot]]:
    assert isinstance(node, ast.Attribute)
    receivers, recv_slots = w.ev_sync(node.value)
    return w.attribute_load_sync(receivers, recv_slots, node.attr, node, callee)


def _subscript_sync(w: Walker, node: ast.AST, callee: bool) -> Tuple[Values, FrozenSet[SyncSlot]]:
    assert isinstance(node, ast.Subscript)
    receivers, recv_slots = w.ev_sync(node.value)
    index = subscript_index(node)
    return subscript_load_sync(w, receivers, recv_slots, index, w.ev(index), node)


def subscript_load_sync(
    w: Walker,
    receivers: Values,
    recv_slots: FrozenSet[SyncSlot],
    index: ast.AST,
    key: Values,
    node: ast.AST,
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    """``receivers[index]``：单遍取值并同步交出被选中子槽的 ``sync_slots``。"""
    found: List[Values] = [w.protocol(receivers, (SUBSCRIPT_MEMBERS[ast.Load],), node, (key,))]
    found_slots: Set[SyncSlot] = set()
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
            km = calls.dict_read_map(w, value)
            if ckey is not None:
                slot = km.get(ckey)
                found.append(slot.values)
                if slot.sync_slots:
                    found_slots.update(slot.sync_slots)
            else:
                found.append(km.all_values())
                for _k, s in km.entries:
                    if s.sync_slots:
                        found_slots.update(s.sync_slots)
                if km.default.sync_slots:
                    found_slots.update(km.default.sync_slots)
            if recv_slots:
                found_slots.update(recv_slots)
        elif isinstance(value, Site):
            found.append(frozenset({value}) if sliced else w.solver.read(("elems", value)))
            if recv_slots:
                found_slots.update(recv_slots)
            local_ss = w.local_seq_sync.get(value)
            if local_ss:
                found_slots.update(local_ss)
        elif isinstance(value, SeqT):
            found.append(frozenset({value}) if sliced else value.elems)
            if recv_slots:
                found_slots.update(recv_slots)
        elif isinstance(value, MapT):
            found.append(value.values)
            if recv_slots:
                found_slots.update(recv_slots)
        elif isinstance(value, Tup):
            position = constant_int(index)
            has_slots = len(value.slots) == len(value.items)
            if sliced:
                found.append(frozenset({SeqT(join(*value.items))}))
                if has_slots:
                    for s in value.slots:
                        found_slots.update(s.sync_slots)
            elif position is not None and -len(value.items) <= position < len(value.items):
                found.append(value.items[position])
                if has_slots and value.slots[position].sync_slots:
                    found_slots.update(value.slots[position].sync_slots)
            else:
                found.append(join(*value.items))
                if has_slots:
                    for s in value.slots:
                        found_slots.update(s.sync_slots)
            if recv_slots:
                found_slots.update(recv_slots)
        elif isinstance(value, Inst) and recv_slots:
            found_slots.update(recv_slots)
    result = join(*found)
    return result, (frozenset(found_slots) if (found_slots and calls.values_need_sync(w, result)) else _EMPTY_SLOTS)


def subscript_load(w: Walker, receivers: Values, index: ast.AST, key: Values, node: ast.AST) -> Values:
    return subscript_load_sync(w, receivers, _EMPTY_SLOTS, index, key, node)[0]


def _call_sync(w: Walker, node: ast.AST, callee: bool) -> Tuple[Values, FrozenSet[SyncSlot]]:
    assert isinstance(node, ast.Call)
    return calls.evaluate_call_sync(w, node)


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


def _bool_op_sync(w: Walker, node: ast.AST, callee: bool) -> Tuple[Values, FrozenSet[SyncSlot]]:
    assert isinstance(node, ast.BoolOp)
    has_dicts = bool(w.dicts)
    has_nl = w.has_nonlocal_targets()
    if not any(_expr_may_mutate(expr, has_dicts=has_dicts, has_nonlocal_targets=has_nl) for expr in node.values[1:]):
        pairs = [w.ev_sync(expr) for expr in node.values]
        for val, _s in pairs[:-1]:
            w.protocol(val, TRUTH, node)
        slots = frozenset().union(*(s for _v, s in pairs))
        return join(*(v for v, _s in pairs)), slots
    operands: List[Values] = []
    slot_parts: List[FrozenSet[SyncSlot]] = []
    snaps: List[Snapshot] = []
    last = len(node.values) - 1
    for idx, expr in enumerate(node.values):
        val, sl = w.ev_sync(expr)
        operands.append(val)
        if sl:
            slot_parts.append(sl)
        if idx < last:
            w.protocol(val, TRUTH, node)
            snaps.append(w.snapshot())
    snaps.append(w.snapshot())
    w.apply_merged(*snaps)
    return join(*operands), (frozenset().union(*slot_parts) if slot_parts else _EMPTY_SLOTS)


def _compare(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Compare)
    left = w.ev(node.left)
    for operator, comparator in zip(node.ops, node.comparators):
        right, right_sync = w.ev_sync(comparator)
        if isinstance(operator, (ast.In, ast.NotIn)):
            w.contains(right, left, node, iter_sync_slots=right_sync)
        elif type(operator) in COMPARE_OPERATORS:
            w.compare(left, type(operator), right, node)
        left = right
    return EMPTY


def _if_exp_sync(w: Walker, node: ast.AST, callee: bool) -> Tuple[Values, FrozenSet[SyncSlot]]:
    assert isinstance(node, ast.IfExp)
    w.protocol(w.ev(node.test), TRUTH, node)
    has_dicts = bool(w.dicts)
    has_nl = w.has_nonlocal_targets()
    if not _expr_may_mutate(node.body, has_dicts=has_dicts, has_nonlocal_targets=has_nl) and not _expr_may_mutate(
        node.orelse, has_dicts=has_dicts, has_nonlocal_targets=has_nl
    ):
        b_val, b_sync = w.ev_sync(node.body, callee)
        e_val, e_sync = w.ev_sync(node.orelse, callee)
        return join(b_val, e_val), (b_sync | e_sync)
    before = w.snapshot()
    body_val, body_sync = w.ev_sync(node.body, callee)
    after_body = w.snapshot()
    w.restore(before)
    else_val, else_sync = w.ev_sync(node.orelse, callee)
    w.apply_merged(after_body, w.snapshot())
    return join(body_val, else_val), (body_sync | else_sync)


def _joined_str(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.JoinedStr)
    for part in node.values:
        if isinstance(part, ast.FormattedValue):
            w.protocol(w.ev(part.value), _CONVERSIONS[part.conversion], part)
            if part.format_spec is not None:
                w.ev(part.format_spec)
    return EMPTY


def _list(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, (ast.List, ast.Set))
    site = calls.new_container(w, node, "set" if isinstance(node, ast.Set) else "list")
    w.local_created_seq_sites.add(site)
    found: List[Values] = []
    elem_sync: Set[SyncSlot] = set()
    count = 0
    for element in node.elts:
        if isinstance(element, ast.Starred):
            raw, raw_sync = w.ev_sync(element.value)
            count = min(2, count + calls.iter_len_cap(w, raw))
            iter_vals, iter_sync = w.iterate_sync(raw, element, iter_sync_slots=raw_sync)
            found.append(iter_vals)
            elem_sync.update(iter_sync)
        else:
            vals, sync = w.ev_sync(element)
            found.append(vals)
            elem_sync.update(sync)
            count = min(2, count + 1)
    items = join(*found)
    calls.add_elements(w, site, items, node, count=count, sync_slots=frozenset(elem_sync))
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
    assert isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp))
    iterable, iter_sync = w.ev_sync(node.generators[0].iter)
    w.frames.append(Frame(w.module.scopes[id(node)], w.frame.source_qual, function=None))
    w.loop_depth += 1
    for index, generator in enumerate(node.generators):
        if index:
            iterable, iter_sync = w.ev_sync(generator.iter)
        elem_vals, elem_sync = w.iterate_sync(iterable, generator.iter, iter_sync_slots=iter_sync)
        w.bind(generator.target, elem_vals, value_sync_slots=elem_sync)
        for condition in generator.ifs:
            w.protocol(w.ev(condition), TRUTH, condition)
    if isinstance(node, ast.DictComp):
        keys = w.ev(node.key)
        values, val_sync = w.ev_sync(node.value)
        w.write_closure_exit(w.frame)
        w.mark_escaped_values(keys)
        w.mark_escaped_values(values)
        w.frames.pop()
        w.loop_depth -= 1
        site = calls.new_container(w, node, "dict")
        calls.init_dict_site(w, site, keymap_from_unknown(values, sync_slots=val_sync), keys)
        calls.hash_keys(w, (site,), keys, node)
        return frozenset({site})
    element, elt_sync = w.ev_sync(node.elt)
    w.write_closure_exit(w.frame)
    w.mark_escaped_values(element)
    w.frames.pop()
    w.loop_depth -= 1
    site = calls.new_container(w, node, "set" if isinstance(node, ast.SetComp) else "list")
    w.local_created_seq_sites.add(site)
    calls.add_elements(w, site, element, node, count=2, sync_slots=elt_sync)
    return frozenset({site})


def _gen_exp(w: Walker, node: ast.AST, callee: bool) -> Values:
    """生成器表达式惰性构造：仅求值首个迭代源并取迭代器，剩余子句推迟到真实消费点推进。"""
    assert isinstance(node, ast.GeneratorExp)
    gen_key = (w.rel, node.lineno, node.col_offset, node.end_col_offset or 0)
    w.local_gen_nodes[gen_key] = node
    iterable, iter_sync = w.ev_sync(node.generators[0].iter)
    iter_slot = calls.create_iter_slot(w, slot_present(iterable, sync_slots=iter_sync), node.generators[0].iter)
    return frozenset({LazyIter("genexp", SLOT_BOTTOM, (iter_slot,), gen_key)})


def _lambda(w: Walker, node: ast.AST, callee: bool) -> Values:
    """lambda 默认值在定义点求值，函数体作为独立单元在真实调用点或逃逸出口求解。"""
    assert isinstance(node, ast.Lambda)
    function = w.program.functions[id(node)]
    calls.write_defaults(w, function)
    return frozenset({Func(function.qual)})


def _named_expr_sync(w: Walker, node: ast.AST, callee: bool) -> Tuple[Values, FrozenSet[SyncSlot]]:
    assert isinstance(node, ast.NamedExpr)
    values, sync_slots = w.ev_sync(node.value)
    w.parents.append(node.target)
    w.bind_name(
        node.target.id,
        values,
        node.target,
        param_aliases=w.expr_param_aliases(node.value),
        sync_slots=sync_slots,
    )
    w.parents.pop()
    w.record_except_point()
    if w.with_raise_acc_stack:
        w.flush_may_raise_snapshot()
    return values, sync_slots


def _await(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Await)
    return w.ev(node.value)


def _yield(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, (ast.Yield, ast.YieldFrom))
    if node.value is not None:
        values, sync_slots = w.ev_sync(node.value)
        calls.publish_escaping_values(w, values)
        w.mark_escaped_values(values)
        w.yields.append(
            w.iterate(values, node, iter_sync_slots=sync_slots) if isinstance(node, ast.YieldFrom) else values
        )
    w.write_closure_exit()
    return EMPTY


def _starred(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Starred)
    vals, sync_slots = w.ev_sync(node.value)
    return w.iterate(vals, node, iter_sync_slots=sync_slots)


def _constant(w: Walker, node: ast.AST, callee: bool) -> Values:
    assert isinstance(node, ast.Constant)
    return frozenset({NONE_VAL}) if node.value is None else EMPTY


EXPRESSIONS_SYNC: Dict[type, SyncHandler] = {
    ast.Name: _name_sync,
    ast.Attribute: _attribute_sync,
    ast.Subscript: _subscript_sync,
    ast.Call: _call_sync,
    ast.BoolOp: _bool_op_sync,
    ast.IfExp: _if_exp_sync,
    ast.NamedExpr: _named_expr_sync,
}

EXPRESSIONS: Dict[type, Handler] = {
    ast.BinOp: _bin_op,
    ast.UnaryOp: _unary_op,
    ast.Compare: _compare,
    ast.JoinedStr: _joined_str,
    ast.List: _list,
    ast.Set: _list,
    ast.Tuple: _tuple,
    ast.Dict: _dict,
    ast.ListComp: _comprehension,
    ast.SetComp: _comprehension,
    ast.DictComp: _comprehension,
    ast.GeneratorExp: _gen_exp,
    ast.Lambda: _lambda,
    ast.Await: _await,
    ast.Yield: _yield,
    ast.YieldFrom: _yield,
    ast.Starred: _starred,
    ast.Constant: _constant,
}
