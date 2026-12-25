"""调用求值：统一实参包 ``CallPack``、单一 ``DictState`` 批处理与逃逸增量同步、``LazyIter``、类构造链与外部 API。"""

from __future__ import annotations

import ast
import functools
from typing import TYPE_CHECKING, Callable, Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

from .ast_nodes import LOCATED, subscript_index
from .binder import Signature, field_signature
from .call_bind import (
    BoundCall,
    CallPack,
    bind_call_pack,
    expand_pos_variants,
    is_keymap_exact,
    merge_call_pack,
    vararg_value,
)
from .frames import PARAM_CALL_DEF, PARAM_CALL_NONE, DictState, NonlocalWrite, Snapshot, SyncSlot
from .model import CALL, CONSTRUCTOR, PROTOCOL
from .program import (
    CLASSMETHOD,
    EXTERNAL_MEMBER,
    GENERATED_INIT,
    METHOD,
    STATIC,
    ClassInfo,
    ClassMember,
    FunctionInfo,
)
from .protocols import (
    BACKWARD,
    DICT_GET,
    DICT_POP,
    DICT_SETDEFAULT,
    DICT_UPDATE,
    EXTERNAL_API,
    EXTERNAL_ATTRIBUTE_SLOTS,
    EXTERNAL_CALL_SLOTS,
    HASH,
    LIST_SORT,
    SUBSCRIPT_MEMBERS,
    TRUTH,
    ProtocolCall,
    ResponderSlot,
    pytest_hook_names,
)
from .solver import default_val_key, field_default_key, field_factory_key, field_key, param_key, return_key
from .type_hints import annotation_values
from .values import (
    EMPTY,
    KEYMAP_BOTTOM,
    KEYMAP_EMPTY,
    MAX_PARTIAL_ARGS,
    NONE_VAL,
    SLOT_ABSENT,
    SLOT_BOTTOM,
    ArgSource,
    CallableT,
    ClassObj,
    ContainerMethod,
    DictView,
    ExternalInst,
    ExternalRef,
    Func,
    Inst,
    KeyMap,
    LazyIter,
    MapT,
    Method,
    NoneVal,
    PartialV,
    PosItem,
    SeqT,
    Site,
    Slot,
    SuperV,
    Tup,
    Value,
    Values,
    cap_partial_args,
    external_instance,
    join,
    keymap_combine,
    keymap_from_unknown,
    keymap_join,
    keymap_overlay,
    make_keymap,
    normalize,
    slot_join,
    slot_overlay,
    slot_present,
)

if TYPE_CHECKING:
    from .walker import Walker

_DICT_KINDS = frozenset({"dict", "kwargs"})
_LIST_ADD = frozenset({"append", "add", "insert"})
_SET_KEY_REMOVALS = frozenset({"discard", "remove"})
_SET_FILTER_UPDATES = frozenset({"intersection_update", "difference_update"})
_HASHED_COLLECTIONS = frozenset({"builtins.set", "builtins.frozenset"})
_EMPTY_CONSTRUCTED = {"builtins.list": "list", "builtins.set": "set"}
_PURE_INSPECT_BUILTINS = frozenset(
    {
        "builtins.callable",
        "builtins.isinstance",
        "builtins.issubclass",
        "builtins.id",
        "builtins.hasattr",
        "builtins.delattr",
        "builtins.hash",
        "builtins.repr",
        "builtins.bool",
        "builtins.len",
        "builtins.str",
        "builtins.dir",
        "builtins.vars",
    }
)
_CONTROLLED_EXTERNALS = frozenset(
    {
        "builtins.list",
        "builtins.tuple",
        "builtins.set",
        "builtins.frozenset",
        "builtins.dict",
        "collections.defaultdict",
        "builtins.sorted",
        "builtins.sum",
        "builtins.any",
        "builtins.all",
        "builtins.min",
        "builtins.max",
        "builtins.enumerate",
        "builtins.zip",
        "builtins.map",
        "builtins.filter",
        "builtins.iter",
        "builtins.reversed",
        "builtins.next",
        "builtins.abs",
        "builtins.int",
        "builtins.float",
        "builtins.round",
        "builtins.format",
        "builtins.print",
        "builtins.type",
        "builtins.getattr",
        "builtins.setattr",
        "typing.cast",
        "functools.partial",
        "functools.reduce",
        "dataclasses.field",
        "dataclasses.replace",
        "copy.copy",
        "copy.deepcopy",
        "bisect.bisect",
        "bisect.bisect_left",
        "bisect.bisect_right",
        "bisect.insort",
        "bisect.insort_left",
        "bisect.insort_right",
    }
)
_SUPER_SIG = Signature(("anchor", "obj"), 2, None, (), None, {}, True)
_ALWAYS_NON_NONE_NODES = (
    ast.UnaryOp,
    ast.BinOp,
    ast.Compare,
    ast.JoinedStr,
    ast.List,
    ast.Tuple,
    ast.Set,
    ast.Dict,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.Lambda,
)


def is_dict_site(value: Value) -> bool:
    return isinstance(value, Site) and value.kind in _DICT_KINDS


def constant_key(node: Optional[ast.AST]) -> Optional[str]:
    """字典的常量字符串键；别的键表达式给 None。"""
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def expr_is_non_none(expr: ast.expr, values: Values) -> bool:
    """判断表达式求值是否确定包含非 ``None`` 成分（零额外 ``Value`` 对象开销）。"""
    if bool(values - {NONE_VAL}):
        return True
    if isinstance(expr, ast.Constant):
        return expr.value is not None
    if isinstance(expr, _ALWAYS_NON_NONE_NODES):
        return True
    if isinstance(expr, ast.IfExp):
        return expr_is_non_none(expr.body, EMPTY) or expr_is_non_none(expr.orelse, EMPTY)
    if isinstance(expr, ast.BoolOp):
        return any(expr_is_non_none(item, EMPTY) for item in expr.values)
    if isinstance(expr, ast.NamedExpr):
        return expr_is_non_none(expr.value, values)
    return False


def library_pack(arguments: Sequence[Values]) -> CallPack:
    """解释器或库发起的无真实源码调用实参包。"""
    return CallPack(tuple(PosItem(slot_present(values)) for values in arguments), KEYMAP_EMPTY)


# --- 单一 DictState 流敏感局部字典、强/弱更新与逃逸增量同步 ----------------------------------------------


def _sync_escaped_dict(w: Walker, site: Site, state: DictState) -> None:
    if state.mapping != KEYMAP_BOTTOM:
        publish_dict_sites(w, state.mapping.all_values())
        w.solver.write(("dict_state", site), frozenset({state.mapping}))
    if state.keys:
        w.solver.write(("dict_keys", site), state.keys)


def init_dict_site(w: Walker, site: Site, mapping: KeyMap, keys: Values) -> None:
    """初始化或循环重入同一字典分配点：循环内或重复经过同分配点自动升格为 ``summary=True``。"""
    prev = w.dicts.get(site)
    if prev is None:
        w.dicts[site] = DictState(mapping=mapping, keys=keys, escaped=False, summary=w.loop_depth > 0)
        return
    state = DictState(
        mapping=keymap_join(prev.mapping, mapping),
        keys=join(prev.keys, keys),
        escaped=prev.escaped,
        summary=True,
    )
    w.dicts[site] = state
    if state.escaped:
        _sync_escaped_dict(w, site, state)


def can_strong_update(w: Walker, all_receivers: Values, site: Site) -> bool:
    """强更新铁律：仅当总接收者精确等于单元素 ``{site}``、属于当前局部且非摘要对象时允许强覆盖。"""
    return len(all_receivers) == 1 and site in w.dicts and not w.dicts[site].summary


def _update_local_dict(w: Walker, site: Site, mutated_map: KeyMap, mutated_keys: Values, *, strong: bool) -> None:
    before = w.dicts[site]
    if strong:
        after_map, after_keys = mutated_map, mutated_keys
    else:
        after_map = keymap_join(before.mapping, mutated_map)
        after_keys = join(before.keys, mutated_keys)
    new_state = DictState(mapping=after_map, keys=after_keys, escaped=before.escaped, summary=before.summary)
    w.dicts[site] = new_state
    if new_state.escaped:
        _sync_escaped_dict(w, site, new_state)


def _ext_mut_keymap(km: KeyMap) -> KeyMap:
    """跨单元外写 ``dict_mut_ext`` 增量映射：仅记录被触碰键的写入，未触碰键保持 ``SLOT_BOTTOM``。"""
    entries: Dict[str, Slot] = {}
    for k, s in km.entries:
        if s.present:
            entries[k] = Slot(
                present=True,
                absent=False,
                values=s.values,
                sources=s.sources,
                has_synthetic=s.has_synthetic,
                non_none=s.non_none,
            )
    default = (
        Slot(
            present=True,
            absent=False,
            values=km.default.values,
            sources=km.default.sources,
            has_synthetic=km.default.has_synthetic,
            non_none=km.default.non_none,
        )
        if km.default.present
        else SLOT_BOTTOM
    )
    return make_keymap(entries, default)


def publish_dict_sites(w: Walker, values: Values) -> None:
    """将即将逃逸出当前单元的局部字典快照发布至 ``Solver``，并标记 ``escaped=True`` 供后续增量同步。"""
    if not values or not w.dicts:
        return
    pending: List[Value] = list(values)
    seen: Set[Site] = set()
    while pending:
        val = pending.pop()
        if is_dict_site(val):
            assert isinstance(val, Site)
            if val in seen or val not in w.dicts:
                continue
            seen.add(val)
            st = w.dicts[val]
            if not st.escaped:
                st = DictState(st.mapping, st.keys, escaped=True, summary=st.summary)
                w.dicts[val] = st
            if st.mapping != KEYMAP_BOTTOM:
                w.solver.write(("dict_state", val), frozenset({st.mapping}))
            if st.keys:
                w.solver.write(("dict_keys", val), st.keys)
            pending.extend(st.mapping.all_values())
        elif isinstance(val, Tup):
            for item in val.items:
                pending.extend(item)
        elif isinstance(val, SeqT):
            pending.extend(val.elems)
        elif isinstance(val, PartialV):
            pending.append(val.func)
            for arg in val.args:
                pending.extend(arg.slot.values)
            pending.extend(val.keywords.all_values())
        elif isinstance(val, LazyIter):
            pending.extend(val.funcs)
            for slot in val.arg_slots:
                pending.extend(slot.values)
        elif isinstance(val, ContainerMethod):
            pending.extend(val.receivers)
        elif isinstance(val, DictView):
            pending.extend(val.sites)


def dict_read_map(w: Walker, site: Site) -> KeyMap:
    """本单元读 ``L ⊔ E``（不回读自身旧 ``dict_state``），他单元读 ``P ⊔ E``。"""
    ext_raw = w.solver.read(("dict_mut_ext", site))
    local = w.dicts.get(site)
    if local is not None:
        cur = local.mapping
        for val in ext_raw:
            if isinstance(val, KeyMap):
                cur = keymap_join(cur, val)
        return cur
    state_raw = w.solver.read(("dict_state", site))
    cur = KEYMAP_BOTTOM
    for val in state_raw:
        if isinstance(val, KeyMap):
            cur = keymap_join(cur, val)
    for val in ext_raw:
        if isinstance(val, KeyMap):
            cur = keymap_join(cur, val)
    return cur


def dict_read_keys(w: Walker, site: Site) -> Values:
    """本单元读 ``L_keys ⊔ E_keys``（绝不回读自身旧 ``dict_keys``），他单元读 ``P_keys ⊔ E_keys``。"""
    ext_keys = w.solver.read(("dict_keys_ext", site))
    local = w.dicts.get(site)
    if local is not None:
        return join(local.keys, ext_keys)
    return join(w.solver.read(("dict_keys", site)), ext_keys)


def dict_read(w: Walker, site: Site, key: Optional[str]) -> Values:
    km = dict_read_map(w, site)
    return km.all_values() if key is None else km.get(key).values


def unpack_mapping(w: Walker, sources: Values, node: ast.AST) -> KeyMap:
    """将任意映射值集解包为统一单调 ``KeyMap``；未就绪时返回 ``KEYMAP_BOTTOM``。"""
    real = [s for s in sources if not isinstance(s, NoneVal)]
    if not real:
        return KEYMAP_BOTTOM
    result = KEYMAP_BOTTOM
    for source in real:
        if is_dict_site(source):
            assert isinstance(source, Site)
            km = dict_read_map(w, source)
        elif isinstance(source, MapT):
            km = keymap_from_unknown(source.values)
        else:
            _keys, vals = mapping_items(w, source, node)
            km = keymap_from_unknown(vals)
        result = keymap_join(result, km)
    return result


def mapping_items(w: Walker, source: Value, node: ast.AST) -> Tuple[Values, Values]:
    if is_dict_site(source):
        assert isinstance(source, Site)
        return dict_read_keys(w, source), dict_read_map(w, source).all_values()
    if isinstance(source, MapT):
        return source.keys, source.values
    single = frozenset({source})
    if isinstance(source, Inst) and w.program.resolve_members(source.cls, "keys"):
        keys = w.iterate(w.protocol(single, ("keys",), node), node)
        return keys, w.protocol(single, (SUBSCRIPT_MEMBERS[ast.Load],), node, (keys,))
    keys_found: List[Values] = []
    values_found: List[Values] = []
    for pair in w.iterate(single, node):
        if isinstance(pair, Tup) and len(pair.items) == 2:
            keys_found.append(pair.items[0])
            values_found.append(pair.items[1])
        else:
            items = w.elements(pair)
            keys_found.append(items)
            values_found.append(items)
    return join(*keys_found), join(*values_found)


def _overlay_spread_into(w: Walker, cur_map: KeyMap, sources: Values, node: ast.AST, all_keys: List[Values]) -> KeyMap:
    for source in sources:
        if isinstance(source, NoneVal):
            continue
        keys, _vals = mapping_items(w, source, node)
        w.protocol(keys, HASH, node)
        if keys:
            all_keys.append(keys)
    return keymap_overlay(cur_map, unpack_mapping(w, sources, node))


_TRACKED_DICT_SOURCE_NODES = (ast.Constant, ast.Name, ast.Attribute, ast.Subscript, ast.Tuple, ast.UnaryOp, ast.BinOp)


def _dict_value_source(w: Walker, expr: Optional[ast.expr]) -> Optional[ArgSource]:
    if expr is not None and isinstance(expr, _TRACKED_DICT_SOURCE_NODES):
        return ArgSource(w.rel, id(w.frame.scope.node), expr)
    return None


def init_dict_literal(w: Walker, site: Site, node: ast.Dict) -> None:
    """字典字面量：从左到右局部 ``keymap_overlay``，写入 ``w.dicts``（逃逸时再发布至 ``Solver``）。"""
    cur_map = KEYMAP_EMPTY
    all_keys: List[Values] = []
    for key, value in zip(node.keys, node.values):
        if key is None:
            cur_map = _overlay_spread_into(w, cur_map, w.ev(value), node, all_keys)
            continue
        kvals = w.ev(key)
        vvals = w.ev(value)
        w.protocol(kvals, HASH, node)
        if kvals:
            all_keys.append(kvals)
        ckey = constant_key(key)
        if ckey is not None:
            entry = make_keymap(
                {
                    ckey: slot_present(
                        vvals, source=_dict_value_source(w, value), non_none=expr_is_non_none(value, vvals)
                    )
                },
                SLOT_ABSENT,
            )
            cur_map = keymap_overlay(cur_map, entry)
        else:
            cur_map = keymap_overlay(cur_map, keymap_from_unknown(vvals))
    init_dict_site(w, site, cur_map, join(*all_keys) if all_keys else EMPTY)


def dict_write(
    w: Walker,
    site: Site,
    ckey: Optional[str],
    keys: Values,
    values: Values,
    node: ast.AST,
    *,
    strong: bool,
    value_source: Optional[ArgSource] = None,
    non_none: bool = False,
) -> None:
    """向字典写入键值：局部满足强更新条件强覆盖，否则弱更新；逃逸态增量同步；外写未触碰键保 ``SLOT_BOTTOM``。"""
    w.protocol(keys, HASH, node)
    if site in w.dicts:
        before = w.dicts[site]
        if ckey is not None:
            entry = make_keymap({ckey: slot_present(values, source=value_source, non_none=non_none)}, SLOT_ABSENT)
            mutated = keymap_overlay(before.mapping, entry)
        else:
            mutated = keymap_overlay(before.mapping, keymap_from_unknown(values))
        _update_local_dict(w, site, mutated, join(before.keys, keys), strong=strong)
        return
    publish_dict_sites(w, values)
    if ckey is not None:
        mut = make_keymap({ckey: slot_present(values, source=value_source, non_none=non_none)}, SLOT_BOTTOM)
    else:
        mut = make_keymap(
            {},
            Slot(present=True, absent=False, values=values, sources=frozenset(), has_synthetic=True, non_none=non_none),
        )
    w.solver.write(("dict_mut_ext", site), frozenset({mut}))
    w.solver.write(("dict_keys_ext", site), keys)


def dict_delete_key(w: Walker, site: Site, ckey: Optional[str], *, strong: bool) -> None:
    """从字典删除键：局部强更新置 ``SLOT_ABSENT``，弱更新保留未删分支；外写仅触碰 ``ckey``。"""
    if site in w.dicts:
        before = w.dicts[site]
        if ckey is not None:
            entries = dict(before.mapping.entries)
            entries[ckey] = SLOT_ABSENT
            mutated = make_keymap(entries, before.mapping.default)
        else:
            mutated = keymap_join(before.mapping, KEYMAP_EMPTY)
        _update_local_dict(w, site, mutated, before.keys, strong=strong)
        return
    if ckey is not None:
        w.solver.write(("dict_mut_ext", site), frozenset({make_keymap({ckey: SLOT_ABSENT}, SLOT_BOTTOM)}))
    else:
        w.solver.write(("dict_mut_ext", site), frozenset({KEYMAP_EMPTY}))


def _dict_clear(w: Walker, site: Site, *, strong: bool) -> None:
    if site in w.dicts:
        _update_local_dict(w, site, KEYMAP_EMPTY, EMPTY, strong=strong)
    else:
        w.solver.write(("dict_mut_ext", site), frozenset({KEYMAP_EMPTY}))


# --- 统一实参求值与调用派发（严格遵循 Python 左到右求值顺序）--------------------------------------------


def _pack_all_values(pack: CallPack) -> Values:
    parts = [item.slot.values for item in pack.pos if item.slot.values]
    kw_vals = pack.keywords.all_values()
    if kw_vals:
        parts.append(kw_vals)
    return join(*parts) if parts else EMPTY


def evaluate_call(w: Walker, node: ast.Call) -> Values:
    func = node.func
    if isinstance(func, ast.Name) and func.id == "super" and w.frame.scope.binding_scope("super") is None:
        return _super(w, node)
    if isinstance(func, ast.Attribute):
        w.parents.append(func)
        receivers = w.ev(func.value)
        for slot in w.expr_sync_slots(func):
            w.solver.mark_sync_slot(slot)
        recv_slots = w.expr_sync_slots(func.value)
        for recv in receivers:
            if isinstance(recv, Inst):
                members = w.program.resolve_members(recv.cls, func.attr)
                if not members or not all(m.kind in (METHOD, STATIC, CLASSMETHOD) for m in members):
                    for owner in w.program.all_mro_owners(recv.cls):
                        if owner in w.program.classes:
                            fslot: SyncSlot = ("field", owner, func.attr)
                            w.solver.mark_sync_slot(fslot)
                            for rslot in recv_slots:
                                w.solver.link_sync_slot(rslot, fslot)
        callees = w.attribute_load(receivers, func.attr, func, callee=True)
        w.parents.pop()
        pack = _evaluate_pack(w, node)
        if func.attr == "__init__":
            for value in receivers:
                if isinstance(value, SuperV):
                    _super_init(w, value, node, pack)
        return invoke(w, callees, node, pack)
    for slot in w.expr_sync_slots(func):
        w.solver.mark_sync_slot(slot)
    p_aliases = w.expr_param_aliases(func)
    callees = w.ev(func, callee=True)
    pack = _evaluate_pack(w, node)
    if p_aliases:
        w.may_called_params.update(p_aliases)
        if len(p_aliases) == 1:
            w.def_called_params = w.def_called_params | p_aliases
    return invoke(w, callees, node, pack)


def eval_pos_items(w: Walker, exprs_seq: Sequence[ast.expr]) -> Tuple[PosItem, ...]:
    """``Call.args`` 与 ``Tuple.elts`` 共用的位置实参求值与星号展开项构造。"""
    scope_id = id(w.frame.scope.node)
    items: List[PosItem] = []
    for expr in exprs_seq:
        if isinstance(expr, ast.Starred):
            items.append(_eval_starred_arg(w, expr))
        else:
            vals = w.ev(expr)
            items.append(
                PosItem(
                    slot_present(
                        vals,
                        source=ArgSource(w.rel, scope_id, expr),
                        non_none=expr_is_non_none(expr, vals),
                    )
                )
            )
    return tuple(items)


def _evaluate_pack(w: Walker, node: ast.Call) -> CallPack:
    scope_id = id(w.frame.scope.node)
    pos_items = eval_pos_items(w, node.args)
    has_star = any(item.starred for item in pos_items)
    kw_map = KEYMAP_EMPTY
    same_layer_dup = False
    direct_kw_spread = False
    exact_kw = True
    for kw in node.keywords:
        if kw.arg is not None:
            vals = w.ev(kw.value)
            entry = make_keymap(
                {
                    kw.arg: slot_present(
                        vals,
                        source=ArgSource(w.rel, scope_id, kw.value),
                        non_none=expr_is_non_none(kw.value, vals),
                    )
                },
                SLOT_ABSENT,
            )
            kw_map, dup = keymap_combine(kw_map, entry)
            same_layer_dup = same_layer_dup or dup
        else:
            direct_kw_spread = True
            unpacked = unpack_mapping(w, w.ev(kw.value), node)
            if not is_keymap_exact(unpacked):
                exact_kw = False
            kw_map, dup = keymap_combine(kw_map, unpacked)
            same_layer_dup = same_layer_dup or dup
    return CallPack(
        pos_items,
        kw_map,
        exact_kw=exact_kw,
        has_star_syntax=has_star,
        direct_kw_spread=direct_kw_spread,
        same_layer_dup=same_layer_dup,
    )


def _eval_starred_arg(w: Walker, arg: ast.Starred) -> PosItem:
    raw = w.ev(arg.value)
    real = [v for v in raw if not isinstance(v, NoneVal)]
    if not real:
        return PosItem(SLOT_BOTTOM, starred=True, tuple_variants=())
    if all(isinstance(v, Tup) for v in real) and len(real) <= MAX_PARTIAL_ARGS:
        variants: List[Tuple[Slot, ...]] = []
        all_elems: List[Values] = []
        for tup in real:
            assert isinstance(tup, Tup)
            row = tup.slots if len(tup.slots) == len(tup.items) else tuple(slot_present(it) for it in tup.items)
            variants.append(row)
            all_elems.extend(tup.items)
        return PosItem(slot_present(join(*all_elems)), starred=True, tuple_variants=tuple(variants))
    return PosItem(slot_present(w.iterate(raw, arg)), starred=True, tuple_variants=None)


def _invoke_one(w: Walker, callee: Value, node: ast.AST, pack: CallPack, *, allow_strong: bool) -> Values:
    if isinstance(callee, Func):
        return call_function(w, w.program.by_qual[callee.qual], node, pack, None, allow_strong=allow_strong)
    if isinstance(callee, Method):
        return call_function(w, w.program.by_qual[callee.qual], node, pack, callee.receiver, allow_strong=allow_strong)
    if isinstance(callee, ContainerMethod):
        return container_methods(
            w, callee.receivers, callee.name, node, pack, allow_strong=(allow_strong and callee.only_receiver)
        )
    if isinstance(callee, ClassObj):
        return construct(w, callee.cls, node, pack)
    if isinstance(callee, Inst):
        members = w.program.resolve_members(callee.cls, "__call__")
        sub_strong = allow_strong and len(members) == 1
        return join(*(invoke_member(w, m, callee, node, pack, CALL, allow_strong=sub_strong) for m in members))
    if isinstance(callee, ExternalRef):
        return _external_call(w, callee.name, node, pack)
    if isinstance(callee, PartialV):
        return _invoke_partial(w, callee, node, pack, allow_strong=allow_strong)
    if isinstance(callee, CallableT):
        w.mark_escaped_values(_pack_all_values(pack))
        return callee.returns
    return EMPTY


def invoke(w: Walker, callees: Values, node: ast.AST, pack: CallPack, *, allow_strong: bool = True) -> Values:
    if not callees:
        return EMPTY
    if len(callees) == 1:
        return _invoke_one(w, next(iter(callees)), node, pack, allow_strong=allow_strong)
    need_fork = bool(w.dicts) or w.has_nonlocal_targets()
    found: List[Values] = []
    if need_fork:
        before = w.snapshot()
        snaps: List[Snapshot] = []
        for callee in callees:
            w.restore(before)
            found.append(_invoke_one(w, callee, node, pack, allow_strong=False))
            snaps.append(w.snapshot())
        w.apply_merged(*snaps)
    else:
        for callee in callees:
            found.append(_invoke_one(w, callee, node, pack, allow_strong=False))
    return join(*found)


def invoke_member(
    w: Walker,
    member: ClassMember,
    receiver: Value,
    node: ast.AST,
    pack: CallPack,
    kind: str,
    *,
    detail: str = "",
    allow_strong: bool = True,
) -> Values:
    """统一的成员接收者绑定与调用入口（``Walker.invoke_member``、``__call__`` 与 ``__init__`` 共用）。"""
    if member.function is None:
        return EMPTY
    if member.kind == STATIC:
        return call_function(w, member.function, node, pack, None, kind, detail=detail, allow_strong=allow_strong)
    if member.kind == CLASSMETHOD:
        assert isinstance(receiver, (Inst, ClassObj))
        return call_function(
            w, member.function, node, pack, ClassObj(receiver.cls), kind, detail=detail, allow_strong=allow_strong
        )
    if member.kind == METHOD:
        return call_function(w, member.function, node, pack, receiver, kind, detail=detail, allow_strong=allow_strong)
    return EMPTY


def _invoke_partial(w: Walker, partial_val: PartialV, node: ast.AST, pack: CallPack, *, allow_strong: bool) -> Values:
    merged = merge_call_pack(partial_val.args, partial_val.keywords, partial_val.exact_kw, pack)
    return invoke(w, frozenset({partial_val.func}), node, merged, allow_strong=allow_strong)


def _apply_nonlocal_effects(w: Walker, effects: Dict[Tuple[int, str], NonlocalWrite], *, allow_strong: bool) -> None:
    active_by_scope = {id(frame.scope.node): frame for frame in w.frames}
    for (scope_id, name), eff in effects.items():
        frame = active_by_scope.get(scope_id)
        if frame is not None:
            if eff.definite and allow_strong:
                frame.names[name] = eff.values
                if eff.origins:
                    frame.var_origins[name] = eff.origins
                else:
                    frame.var_origins.pop(name, None)
            else:
                frame.names[name] = join(frame.names.get(name, EMPTY), eff.values)
                if eff.origins:
                    frame.var_origins[name] = frame.var_origins.get(name, frozenset()) | eff.origins
        elif w.solver.caller_can_supply(w.unit, scope_id):
            prev = w.nl_writes.get((scope_id, name))
            if eff.definite and allow_strong:
                w.nl_writes[(scope_id, name)] = eff
            elif prev is None:
                w.nl_writes[(scope_id, name)] = NonlocalWrite(eff.values, eff.origins, definite=False)
            else:
                w.nl_writes[(scope_id, name)] = NonlocalWrite(
                    join(prev.values, eff.values), prev.origins | eff.origins, definite=False
                )


def _extract_callable_quals(values: Values) -> Set[str]:
    quals: Set[str] = set()
    pending: List[Value] = list(values)
    seen: Set[Value] = set()
    while pending:
        val = pending.pop()
        if val in seen:
            continue
        seen.add(val)
        if isinstance(val, (Func, Method)):
            quals.add(val.qual)
        elif isinstance(val, PartialV):
            pending.append(val.func)
    return quals


def _propagate_sync_param_nonlocal(w: Walker, function: FunctionInfo, bound: BoundCall, *, allow_strong: bool) -> None:
    """高阶同步调用沿形参调用摘要回传闭包 ``nonlocal`` 写效果，并向上层包装函数转交形参调用摘要。"""
    for pname, slot in bound.slots.items():
        mode = w.solver.read_param_call_mode(function.qual, pname)
        if mode == PARAM_CALL_NONE:
            continue
        slot_def = mode == PARAM_CALL_DEF and allow_strong and not slot.absent
        if slot.sources:
            outer_aliases: Set[str] = set()
            all_same_unit = True
            for src in slot.sources:
                if src.rel == w.rel:
                    outer_aliases.update(w.expr_param_aliases(src.expr))
                else:
                    all_same_unit = False
            if outer_aliases:
                w.may_called_params.update(outer_aliases)
                if slot_def and all_same_unit and not slot.has_synthetic and len(outer_aliases) == 1:
                    w.def_called_params = w.def_called_params | frozenset(outer_aliases)
        if not slot.values:
            continue
        cb_quals = _extract_callable_quals(slot.values)
        if not cb_quals:
            continue
        cb_strong = slot_def and len(cb_quals) == 1 and len(slot.values) == 1
        for cb_qual in cb_quals:
            cb_nl = w.solver.read_nonlocal_out(cb_qual)
            if cb_nl:
                _apply_nonlocal_effects(w, cb_nl, allow_strong=cb_strong)


def call_function(
    w: Walker,
    function: FunctionInfo,
    node: ast.AST,
    pack: CallPack,
    receiver: Optional[Value],
    kind: str = CALL,
    *,
    detail: str = "",
    allow_strong: bool = True,
) -> Values:
    signature = function.signature
    assert signature is not None
    recv_slot = slot_present(frozenset({receiver})) if receiver is not None else None
    bound = bind_call_pack(signature, pack, receiver=recv_slot)
    w.record(kind, function.qual, node, binding=bound.binding if kind in (CALL, CONSTRUCTOR) else None, detail=detail)
    if isinstance(receiver, (Inst, ClassObj)) and function.owner is not None and function.kind in (METHOD, CLASSMETHOD):
        for anc in w.program.resolve_members(receiver.cls, function.name, start_after=function.owner.cid):
            if anc.function is not None and anc.function.is_abstract_interface:
                w.record(PROTOCOL, anc.function.qual, node, detail="abstract_override")
    w.deliver_free_vars(function)
    pass_arguments(w, function, bound)
    nl_out = w.solver.read_nonlocal_out(function.qual)
    if nl_out:
        _apply_nonlocal_effects(w, nl_out, allow_strong=allow_strong)
    _propagate_sync_param_nonlocal(w, function, bound, allow_strong=allow_strong)
    return w.solver.read(return_key(function.qual))


def _sync_slot_param(w: Walker, dst_slot: SyncSlot, values: Values, sources: Iterable[ArgSource]) -> None:
    for src in sources:
        if src.rel == w.rel:
            for src_slot in w.expr_sync_slots(src.expr):
                w.solver.link_sync_slot(src_slot, dst_slot)
    if w.has_capturing_closure(values) and w.solver.watch_sync_slot(dst_slot, w.solver.current):
        w.deliver_active_captures(values)


def pass_arguments(w: Walker, function: FunctionInfo, bound: BoundCall) -> None:
    """按统一绑定结果写所有具名形参（含 ``receiver``）、缺省默认值、``*args`` 与 ``**kwargs``。"""
    signature = function.signature
    assert signature is not None
    for name, slot in bound.slots.items():
        if slot.values:
            publish_dict_sites(w, slot.values)
            w.solver.write(param_key(function.qual, name), slot.values)
        _sync_slot_param(w, ("param", function.qual, name), slot.values, slot.sources)
        if slot.absent and name in signature.defaults:
            def_vals = w.solver.read(default_val_key(function.qual, name))
            if def_vals:
                w.solver.write(param_key(function.qual, name), def_vals)
    if signature.vararg is not None:
        vval = vararg_value(bound)
        if vval:
            publish_dict_sites(w, vval)
            w.solver.write(param_key(function.qual, signature.vararg), vval)
        var_sources = [src for item in bound.var_pos_items for src in item.slot.sources]
        _sync_slot_param(w, ("param", function.qual, signature.vararg), vval, var_sources)
    if signature.kwarg is not None and bound.var_kw_map != KEYMAP_BOTTOM:
        kw_vals = bound.var_kw_map.all_values()
        publish_dict_sites(w, kw_vals)
        w.solver.write(param_key(function.qual, signature.kwarg), frozenset({bound.var_kw_map}))
        kw_sources = [src for _k, s in bound.var_kw_map.entries for src in s.sources]
        _sync_slot_param(w, ("param", function.qual, signature.kwarg), kw_vals, kw_sources)


# --- 类构造与 super -------------------------------------------------------------------------------------


def construct(w: Walker, cid: str, node: ast.AST, pack: CallPack) -> Values:
    w.solver.record_constructed(cid)
    w.local_created_classes.add(cid)
    instance = Inst(cid)
    _initialize(w, cid, instance, node, pack, None)
    for new_member in w.program.resolve_members(cid, "__new__"):
        if new_member.kind in (METHOD, STATIC, CLASSMETHOD) and new_member.function is not None:
            # __new__ 即使没写 @staticmethod，在 Python 里也是静态方法但隐式接收 cls。
            call_function(w, new_member.function, node, pack, ClassObj(cid), CONSTRUCTOR)
    return frozenset({instance})


def _initialize(
    w: Walker,
    cid: str,
    instance: Inst,
    node: ast.AST,
    pack: CallPack,
    start_after: Optional[str],
    *,
    detail: str = "dataclass_init",
) -> None:
    for member in w.program.resolve_members(cid, "__init__", start_after):
        if member.kind in (METHOD, STATIC, CLASSMETHOD):
            call_kind = PROTOCOL if detail == "dataclasses.replace" else (CONSTRUCTOR if start_after is None else CALL)
            call_detail = detail if call_kind == PROTOCOL else ""
            invoke_member(w, member, instance, node, pack, call_kind, detail=call_detail)
        elif member.kind == GENERATED_INIT:
            generated = w.program.classes[member.owner]
            all_specs = w.program.all_fields(generated.cid)
            init_specs = [spec for spec in all_specs if spec.init]
            sig = field_signature(init_specs)
            bound = bind_call_pack(sig, pack, receiver=slot_present(frozenset({instance})))
            single = frozenset({instance})
            init_var_args: List[Values] = []
            for spec in all_specs:
                if not spec.init:
                    if spec.factory_expr is not None:
                        factories = w.solver.read(field_factory_key(spec.owner, spec.name))
                        eff_vals = invoke(w, factories, spec.factory_expr, library_pack(()))
                        w.attribute_store(single, spec.name, eff_vals, node)
                    continue
                slot = bound.slot(spec.name)
                if slot.is_bottom:
                    continue
                eff_parts: List[Values] = [slot.values] if slot.values else []
                if slot.absent:
                    if spec.default_expr is not None:
                        eff_parts.append(w.solver.read(field_default_key(spec.owner, spec.name)))
                    if spec.factory_expr is not None:
                        factories = w.solver.read(field_factory_key(spec.owner, spec.name))
                        eff_parts.append(invoke(w, factories, spec.factory_expr, library_pack(())))
                eff_vals = join(*eff_parts)
                if spec.is_initvar:
                    init_var_args.append(eff_vals)
                    continue
                if slot.present or (slot.absent and spec.has_default):
                    if generated.is_namedtuple:
                        if eff_vals:
                            publish_dict_sites(w, eff_vals)
                            w.solver.write(field_key(instance.cls, spec.name), eff_vals)
                    else:
                        w.attribute_store(single, spec.name, eff_vals, node)
            _post_init(w, generated, instance, node, detail, operands=tuple(init_var_args))
        elif member.kind == EXTERNAL_MEMBER:
            _invoke_external_init_slot(w, member.owner, node, pack)


def _post_init(
    w: Walker,
    generated: ClassInfo,
    instance: Inst,
    node: ast.AST,
    detail: str,
    *,
    operands: Sequence[Values] = (),
) -> None:
    """dataclass 装饰时若 MRO 存在 ``__post_init__``，运行期经实例派发给首提供者，并按序传入 ``InitVar`` 实参。"""
    if generated.generated_init and w.program.resolve_members(generated.cid, "__post_init__"):
        for post_member in w.program.resolve_members(instance.cls, "__post_init__"):
            w.invoke_member(PROTOCOL, post_member, instance, node, operands, detail=detail)


def _zero_arg_super(w: Walker) -> Values:
    frame = w.method_frame()
    if frame is None or frame.function is None or frame.function.owner is None:
        return EMPTY
    signature = frame.function.signature
    assert signature is not None
    owner = frame.function.owner.cid
    receivers = frame.names.get(signature.positional[0], EMPTY) if signature.positional else EMPTY
    return frozenset({SuperV(owner, receivers)})


def _super(w: Walker, node: ast.Call) -> Values:
    pack = _evaluate_pack(w, node)
    if not pack.pos and not pack.has_star_syntax:
        return _zero_arg_super(w)
    if len(pack.pos) == 2 and not any(item.starred for item in pack.pos):
        owners = [value.cls for value in pack.pos[0].slot.values if isinstance(value, ClassObj)]
        receivers = pack.pos[1].slot.values
        return frozenset(SuperV(owner, receivers) for owner in owners)
    if any(item.starred for item in pack.pos):
        found: List[Values] = []
        variants = expand_pos_variants(pack.pos)
        if variants is not None and any(len(row) == 0 for row in variants):
            found.append(_zero_arg_super(w))
        bound = bind_call_pack(_SUPER_SIG, pack)
        if bound.slot("anchor").present and bound.slot("obj").present:
            owners = [value.cls for value in bound.values("anchor") if isinstance(value, ClassObj)]
            receivers = bound.values("obj")
            found.append(frozenset(SuperV(owner, receivers) for owner in owners))
        return join(*found)
    return EMPTY


def _super_init(w: Walker, value: SuperV, node: ast.AST, pack: CallPack) -> None:
    for receiver in value.receivers:
        if isinstance(receiver, Inst):
            for member in w.program.resolve_members(receiver.cls, "__init__", value.owner):
                if member.kind in (GENERATED_INIT, EXTERNAL_MEMBER):
                    _initialize(w, receiver.cls, receiver, node, pack, value.owner)


# --- 外部 API（精确协议元数、LazyIter 与统一 BoundCall）-------------------------------------------------


def _protocol_operand_shapes(bound: BoundCall, use: ProtocolCall) -> List[Tuple[Values, ...]]:
    """按协议元数生成调用操作数形状：
    - ``omit_if_none=True``（仅 ``round``）：缺省或显式 ``None`` 走 0 参，非 ``None`` 走 1 参；
    - 其余（如 ``format``、``deepcopy``、``insort``）：未就绪不抢跑，就绪后始终传 1 参（不误触发默认值）。
    """
    if not use.operands:
        return [()]
    shapes: List[Tuple[Values, ...]] = [()]
    for param in use.operands:
        if param is None:
            shapes = [(*row, EMPTY) for row in shapes]
            continue
        slot = bound.slot(param)
        if slot.is_bottom:
            return []
        next_shapes: List[Tuple[Values, ...]] = []
        if use.omit_if_none:
            if slot.absent or slot.has_none:
                next_shapes.extend(shapes)
            if slot.non_none or bool(slot.values - {NONE_VAL}) or (slot.present and not slot.has_none):
                next_shapes.extend((*row, slot.values) for row in shapes)
        else:
            next_shapes.extend((*row, slot.values) for row in shapes)
        shapes = next_shapes
    return list(dict.fromkeys(shapes))


def _external_call(w: Walker, name: str, node: ast.AST, pack: CallPack) -> Values:
    api = EXTERNAL_API.get(name)
    if api is None:
        if name not in _PURE_INSPECT_BUILTINS:
            w.mark_escaped_values(_pack_all_values(pack))
        return external_instance(w.program.index.externals, name)
    bound = bind_call_pack(api.signature, pack)
    if name not in _PURE_INSPECT_BUILTINS and name not in _CONTROLLED_EXTERNALS:
        w.mark_escaped_values(_pack_all_values(pack))
    _invoke_call_slots(w, name, bound, node)
    answered: List[Values] = []
    for use in api.protocols:
        operand_shapes = _protocol_operand_shapes(bound, use)
        for vals in _param_value_groups(bound, api.signature.vararg, use.param):
            for operands in operand_shapes:
                answered.append(w.protocol(vals, use.chain, node, operands))
    iterated = [
        w.iterate(vals, node)
        for param in api.iterates
        for vals in _param_value_groups(bound, api.signature.vararg, param)
    ]
    result_fn = _EXTERNAL_RESULTS.get(name)
    produced = (
        external_instance(w.program.index.externals, name)
        if result_fn is None
        else result_fn(w, name, bound, iterated, node)
    )
    return join(
        produced,
        *(answered if api.protocol_result else ()),
        *(bound.values(param) for param in api.returns if bound.slot(param).present),
    )


def _param_value_groups(bound: BoundCall, vararg_name: Optional[str], param: str) -> List[Values]:
    if param == vararg_name:
        if bound.var_pos_variants is not None and len(bound.var_pos_variants) == 1:
            return [slot.values for slot in bound.var_pos_variants[0]]
        return [item.slot.values for item in bound.var_pos_items if item.slot.present]
    slot = bound.slot(param)
    return [slot.values] if slot.present else []


def new_container(w: Walker, node: ast.AST, kind: str) -> Site:
    assert isinstance(node, LOCATED)
    return Site(w.rel, node.lineno, node.col_offset, kind)


def _collected(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    if name == "builtins.sorted":
        _order(w, bound, join(*iterated), ast.Lt, node)
    if name in _HASHED_COLLECTIONS:
        w.protocol(join(*iterated), HASH, node)
    if name in _EMPTY_CONSTRUCTED:
        iter_slot = bound.slot("iterable")
        if iter_slot.absent:
            site = new_container(w, node, _EMPTY_CONSTRUCTED[name])
            if iterated:
                add_elements(w, site, join(*iterated), node, mark_non_empty=True)
            return frozenset({site})
    if iterated:
        return frozenset({SeqT(join(*iterated))})
    return external_instance(w.program.index.externals, name)


def _dict(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    """``dict(*args, **kw)``：完整保留 ``iterable`` 省略与传参双分支并写入局部 ``w.dicts``。"""
    site = new_container(w, node, "dict")
    all_keys: List[Values] = []
    iter_slot = bound.slot("iterable")
    base_map = KEYMAP_BOTTOM
    if not iter_slot.is_bottom:
        if iter_slot.present:
            base_map = keymap_join(base_map, _overlay_spread_into(w, KEYMAP_EMPTY, iter_slot.values, node, all_keys))
        if iter_slot.absent:
            base_map = keymap_join(base_map, KEYMAP_EMPTY)
    cur_map = keymap_overlay(base_map, bound.var_kw_map)
    init_dict_site(w, site, cur_map, join(*all_keys) if all_keys else EMPTY)
    return frozenset({site})


def _defaultdict(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    """``collections.defaultdict(default_factory=None, /, *args, **kwargs)``：零参调用非 ``None`` 工厂并产出 ``MapT``。"""
    all_keys: List[Values] = []
    all_vals: List[Values] = []
    factory_slot = bound.slot("default_factory")
    if factory_slot.present:
        factories = factory_slot.values - {NONE_VAL}
        if factories:
            w.mark_escaped_values(factories)
            # defaultdict(dict) 每个缺失键对应独立字典实例，直接抽象为摘要 MapT，避免共享单一流敏感 Site 引起跨键震荡
            dict_factories = frozenset(v for v in factories if isinstance(v, ExternalRef) and v.name == "builtins.dict")
            other_factories = factories - dict_factories
            if dict_factories:
                all_vals.append(frozenset({MapT(EMPTY, EMPTY)}))
            if other_factories:
                produced = invoke(w, other_factories, node, library_pack(()))
                if produced:
                    all_vals.append(produced)
    if bound.var_pos_items:
        pos_vals = join(*(item.slot.values for item in bound.var_pos_items if item.slot.present))
        for source in pos_vals:
            if isinstance(source, NoneVal):
                continue
            keys, vals = mapping_items(w, source, node)
            w.protocol(keys, HASH, node)
            if keys:
                all_keys.append(keys)
            if vals:
                all_vals.append(vals)
    kw_vals = bound.var_kw_map.all_values()
    if kw_vals:
        all_vals.append(kw_vals)
    if all_keys or all_vals:
        return frozenset({MapT(join(*all_keys), join(*all_vals))})
    return external_instance(w.program.index.externals, name)


def _tested(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    w.protocol(join(*iterated), TRUTH, node)
    return EMPTY


def _summed(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    elements = join(*iterated)
    total = bound.values("start")
    while True:
        merged = join(total, w.binary(total, ("__add__",), elements, "__radd__", node))
        if merged == total:
            return total
        total = merged


def _create_iter_slot(w: Walker, raw_slot: Slot, node: ast.AST) -> Slot:
    """迭代器创建期原语：对输入序列立即取迭代器（触发 ``__iter__``、不提前调 ``__getitem__``），保留空态。"""
    if raw_slot.is_bottom:
        return SLOT_BOTTOM
    real = frozenset(v for v in raw_slot.values if not isinstance(v, NoneVal))
    if not real:
        return raw_slot
    iter_vals = w.iterator(real, node)
    return Slot(
        present=raw_slot.present,
        absent=raw_slot.absent,
        values=iter_vals,
        sources=raw_slot.sources,
        has_synthetic=raw_slot.has_synthetic,
        non_none=raw_slot.non_none,
    )


def _enumerated(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    iter_slot = bound.slot("iterable")
    if iter_slot.is_bottom:
        return EMPTY
    return frozenset({LazyIter("enumerate", EMPTY, (_create_iter_slot(w, iter_slot, node),))})


def _zipped(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    if bound.var_pos_variants is not None:
        if not bound.var_pos_variants:
            return EMPTY
        found: List[Value] = []
        for row in bound.var_pos_variants:
            if row:
                created = tuple(_create_iter_slot(w, s, node) for s in row)
                found.append(LazyIter("zip", EMPTY, created))
            else:
                found.append(LazyIter("zip_empty", EMPTY, ()))
        return normalize(frozenset(found)) if found else EMPTY
    slots = tuple(_create_iter_slot(w, item.slot, node) for item in bound.var_pos_items if item.slot.present)
    return frozenset({LazyIter("zip_var", EMPTY, slots)}) if slots else EMPTY


def _reduce(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    fn_slot = bound.slot("function")
    seq_slot = bound.slot("sequence")
    init_slot = bound.slot("initial")
    if fn_slot.is_bottom or seq_slot.is_bottom or init_slot.is_bottom:
        return EMPTY
    for src in fn_slot.sources:
        if src.rel == w.rel:
            for s in w.expr_sync_slots(src.expr):
                w.solver.mark_sync_slot(s)
    funcs = fn_slot.values
    iter_slot = _create_iter_slot(w, seq_slot, node)
    elem_slot = _advance_iter_slot(w, iter_slot, node)
    if elem_slot.is_bottom:
        return EMPTY
    if not elem_slot.present:
        return init_slot.values if init_slot.present else EMPTY
    real_seqs = [v for v in seq_slot.values if not isinstance(v, NoneVal)]
    if (
        init_slot.absent
        and not init_slot.present
        and real_seqs
        and all(isinstance(v, Tup) and len(v.items) == 1 for v in real_seqs)
    ):
        return elem_slot.values
    w.deliver_active_captures(funcs)
    acc = join(
        init_slot.values if init_slot.present else EMPTY,
        elem_slot.values if init_slot.absent else EMPTY,
    )
    while True:
        step = invoke(w, funcs, node, library_pack((acc, elem_slot.values)))
        merged = join(acc, step)
        if merged == acc:
            return merged
        acc = merged


def _iter(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    sentinel = bound.slot("sentinel")
    obj = bound.values("object")
    found: List[Values] = []
    if sentinel.absent:
        found.append(w.iterator(obj, node))
    if sentinel.present:
        found.append(frozenset({LazyIter("iter_sentinel", obj, ())}))
    return join(*found)


def _map(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    funcs = bound.values("func")
    if bound.var_pos_variants is not None:
        if not bound.var_pos_variants:
            return EMPTY
        found: List[Value] = []
        for row in bound.var_pos_variants:
            if row:
                created = tuple(_create_iter_slot(w, s, node) for s in row)
                found.append(LazyIter("map", funcs, created))
        return normalize(frozenset(found)) if found else EMPTY
    slots = tuple(_create_iter_slot(w, item.slot, node) for item in bound.var_pos_items if item.slot.present)
    return frozenset({LazyIter("map", funcs, slots)}) if slots else EMPTY


def _filter(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    fn_slot = bound.slot("function")
    iter_slot = bound.slot("iterable")
    if fn_slot.is_bottom or iter_slot.is_bottom:
        return EMPTY
    return frozenset({LazyIter("filter", fn_slot.values, (_create_iter_slot(w, iter_slot, node),))})


def _advance_iter_slot(w: Walker, iter_slot: Slot, node: ast.AST) -> Slot:
    """推进已创建迭代器槽：区分确定空容器（不触发回调）与非空，并对动态字典视图实时读取最新状态。"""
    if iter_slot.is_bottom:
        return SLOT_BOTTOM
    real = [v for v in iter_slot.values if not isinstance(v, NoneVal)]
    if not real:
        return slot_present(EMPTY) if (iter_slot.non_none or iter_slot.present) else SLOT_ABSENT
    acc = SLOT_BOTTOM
    for val in real:
        if isinstance(val, Tup):
            if val.items:
                acc = slot_join(acc, slot_present(join(*val.items)))
            else:
                acc = slot_join(acc, SLOT_ABSENT)
        elif isinstance(val, DictView):
            for site in val.sites:
                km = dict_read_map(w, site)
                if km == KEYMAP_BOTTOM:
                    acc = slot_join(acc, SLOT_BOTTOM)
                elif km == KEYMAP_EMPTY:
                    acc = slot_join(acc, SLOT_ABSENT)
                elif val.kind == "keys":
                    acc = slot_join(acc, slot_present(dict_read_keys(w, site)))
                elif val.kind == "values":
                    acc = slot_join(acc, slot_present(km.all_values()))
                else:
                    acc = slot_join(acc, slot_present(frozenset({Tup((dict_read_keys(w, site), km.all_values()))})))
        elif is_dict_site(val):
            assert isinstance(val, Site)
            km = dict_read_map(w, val)
            if km == KEYMAP_BOTTOM:
                acc = slot_join(acc, SLOT_BOTTOM)
            elif km == KEYMAP_EMPTY:
                acc = slot_join(acc, SLOT_ABSENT)
            else:
                acc = slot_join(acc, slot_present(dict_read_keys(w, val)))
        elif isinstance(val, Site):
            elems = w.solver.read(("elems", val))
            if elems or w.solver.read_origins(("has_elem", val)):
                acc = slot_join(acc, slot_present(elems))
            else:
                acc = slot_join(acc, SLOT_ABSENT)
        elif isinstance(val, SeqT):
            acc = slot_join(acc, slot_present(val.elems))
        elif isinstance(val, MapT):
            acc = slot_join(acc, slot_present(val.keys))
        elif isinstance(val, LazyIter):
            nested = consume_lazy_iter_slot(w, val, node)
            acc = slot_join(acc, nested)
        else:
            acc = slot_join(acc, slot_present(w.advance(frozenset({val}), node)))
    return acc


def consume_lazy_iter_slot(w: Walker, lazy: LazyIter, node: ast.AST) -> Slot:
    if lazy.op == "seqiter":
        return slot_present(w.protocol(lazy.arg_slots[0].values, ("__getitem__",), node))
    if lazy.op == "iter_sentinel":
        w.deliver_active_captures(lazy.funcs)
        res = invoke(w, lazy.funcs, node, library_pack(()))
        return slot_present(res)
    if lazy.op == "filter":
        elem_slot = _advance_iter_slot(w, lazy.arg_slots[0], node)
        if not elem_slot.present:
            return SLOT_BOTTOM if elem_slot.is_bottom else SLOT_ABSENT
        callables = lazy.funcs - {NONE_VAL}
        if callables:
            w.deliver_active_captures(callables)
            pred_res = invoke(w, callables, node, library_pack((elem_slot.values,)))
            w.protocol(pred_res, TRUTH, node)
        if NONE_VAL in lazy.funcs:
            w.protocol(elem_slot.values, TRUTH, node)
        return elem_slot
    if lazy.op == "map":
        col_vals: List[Values] = []
        for col_slot in lazy.arg_slots:
            consumed = _advance_iter_slot(w, col_slot, node)
            if consumed.is_bottom:
                return SLOT_BOTTOM
            if not consumed.present:
                return SLOT_ABSENT
            col_vals.append(consumed.values)
        w.deliver_active_captures(lazy.funcs)
        res = invoke(w, lazy.funcs, node, library_pack(tuple(col_vals)))
        return slot_present(res)
    if lazy.op == "enumerate":
        elem_slot = _advance_iter_slot(w, lazy.arg_slots[0], node)
        if not elem_slot.present:
            return SLOT_BOTTOM if elem_slot.is_bottom else SLOT_ABSENT
        return slot_present(frozenset({Tup((EMPTY, elem_slot.values))}))
    if lazy.op == "zip":
        col_vals = []
        for col_slot in lazy.arg_slots:
            consumed = _advance_iter_slot(w, col_slot, node)
            if consumed.is_bottom:
                return SLOT_BOTTOM
            if not consumed.present:
                return SLOT_ABSENT
            col_vals.append(consumed.values)
        return slot_present(frozenset({Tup(tuple(col_vals))}))
    if lazy.op == "zip_var":
        col_vals = []
        for col_slot in lazy.arg_slots:
            consumed = _advance_iter_slot(w, col_slot, node)
            if consumed.is_bottom:
                return SLOT_BOTTOM
            if not consumed.present:
                return SLOT_ABSENT
            col_vals.append(consumed.values)
        return slot_present(frozenset({SeqT(join(*col_vals))})) if col_vals else SLOT_ABSENT
    return SLOT_ABSENT


def consume_lazy_iter(w: Walker, lazy: LazyIter, node: ast.AST) -> Values:
    return consume_lazy_iter_slot(w, lazy, node).values


def _reversed(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    return w.iterator(bound.values("sequence"), node, BACKWARD)


def _next(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    return w.advance(bound.values("iterator"), node)


def _pick(operator: type, w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    items = _param_value_groups(bound, "args", "args")
    joined = join(*items)
    found: List[Values] = []
    if bound.var_pos_variants is not None:
        if any(len(row) == 1 for row in bound.var_pos_variants):
            found.append(w.iterate(joined, node))
        if any(len(row) >= 2 for row in bound.var_pos_variants):
            found.append(joined)
    else:
        plain = sum(1 for item in bound.var_pos_items if not item.starred)
        spread = plain < len(bound.var_pos_items)
        if plain == 1 or (plain == 0 and spread):
            found.append(w.iterate(joined, node))
        if plain >= 2 or spread:
            found.append(joined)
    candidates = join(*found)
    _order(w, bound, candidates, operator, node)
    return candidates


def _order(w: Walker, bound: BoundCall, items: Values, operator: type, node: ast.AST) -> None:
    """``sorted`` / ``list.sort`` / ``min`` / ``max``：按 ``key`` 槽精确区分回调、缺失与显式 ``None``，
    未就绪时不提前比较原元素，且绝不交叉比较原元素与回调返回值。"""
    key_slot = bound.slot("key")
    for src in key_slot.sources:
        if src.rel == w.rel:
            for s in w.expr_sync_slots(src.expr):
                w.solver.mark_sync_slot(s)
    callables = key_slot.values - {NONE_VAL}
    if callables:
        w.deliver_active_captures(callables)
        key_results = invoke(w, callables, node, library_pack((items,)))
        w.compare(key_results, operator, key_results, node)
    if key_slot.absent or key_slot.has_none:
        w.compare(items, operator, items, node)


def _type(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    bases = bound.slot("bases")
    found: List[Values] = []
    if bases.present:
        w.mark_escaped_values(bound.values("dict"))
        found.append(external_instance(w.program.index.externals, name))
    if bases.absent:
        found.append(frozenset(ClassObj(v.cls) for v in bound.values("object") if isinstance(v, Inst)))
    return join(*found)


def _getattr(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    receivers = bound.values("object")
    attr_names = sorted(bound.slot("name").const_strs())
    return join(*(w.attribute_load(receivers, attr, node, callee=False) for attr in attr_names))


def _setattr(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    val_slot = bound.slot("value")
    if val_slot.present:
        receivers = bound.values("object")
        name_slot = bound.slot("name")
        val_sync_slots: Set[SyncSlot] = set()
        for src in val_slot.sources:
            if src.rel == w.rel:
                val_sync_slots.update(w.expr_sync_slots(src.expr))
        const_names = sorted(name_slot.const_strs())
        all_const = (
            not name_slot.has_synthetic
            and bool(name_slot.sources)
            and all(isinstance(src.expr, ast.Constant) and isinstance(src.expr.value, str) for src in name_slot.sources)
        )
        for attr in const_names:
            w.attribute_store(receivers, attr, val_slot.values, node, value_sync_slots=val_sync_slots or None)
        if not all_const:
            w.dynamic_attribute_store(receivers, val_slot.values, node, value_sync_slots=val_sync_slots or None)
    return EMPTY


def runtime_type_values(w: Walker, values: Values) -> Values:
    found: Set[Value] = set()
    for value in values:
        if isinstance(value, ClassObj):
            found.add(Inst(value.cls))
        elif isinstance(value, ExternalRef):
            found.update(external_instance(w.program.index.externals, value.name))
    return frozenset(found) if found else EMPTY


def _cast(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    """延迟解析 ``typing.cast(typ, val)``：仅在绑定到 ``typ`` 槽时按真实来源作用域求类型。"""
    typ_slot = bound.slot("typ")
    found: List[Values] = [runtime_type_values(w, typ_slot.values)]
    for src in typ_slot.sources:
        module = w.program.modules[src.rel]
        scope = module.scopes[src.scope_id]
        found.append(annotation_values(w.program, scope, module, src.expr, allow_forward=True))
    return join(*found)


def _replace(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    """``dataclasses.replace(obj, **changes)``：按 ``instance.cls`` 可初始化字段组装 ``CallPack`` 走 ``_initialize``。"""
    instances = frozenset(value for value in bound.values("obj") if isinstance(value, Inst))
    for instance in instances:
        fields = w.program.init_fields(instance.cls)
        if fields:
            entries: Dict[str, Slot] = {}
            single = frozenset({instance})
            for spec in fields:
                change_slot = bound.var_kw_map.get(spec.name)
                if spec.is_initvar:
                    if change_slot.present:
                        entries[spec.name] = change_slot
                elif change_slot.is_bottom:
                    entries[spec.name] = SLOT_BOTTOM
                elif change_slot.absent:
                    existing = w.attribute_load(single, spec.name, node, callee=False)
                    entries[spec.name] = slot_overlay(slot_present(existing), change_slot)
                else:
                    entries[spec.name] = change_slot
            for k, s in bound.var_kw_map.entries:
                if k not in entries and s.present:
                    entries[k] = s
            replace_pack = CallPack((), make_keymap(entries, bound.var_kw_map.default), exact_kw=False)
            _initialize(w, instance.cls, instance, node, replace_pack, None, detail="dataclasses.replace")
        else:
            for k, slot in bound.var_kw_map.entries:
                if slot.present:
                    w.attribute_store(frozenset({instance}), k, slot.values, node)
            _initialize(
                w,
                instance.cls,
                instance,
                node,
                CallPack((), bound.var_kw_map, exact_kw=False),
                None,
                detail="dataclasses.replace",
            )
    return instances


def _partial(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    funcs = bound.values("func")
    if not funcs:
        return EMPTY
    new_pos = bound.var_pos_items
    layer_kw = bound.var_kw_map
    layer_exact = bound.var_kw_exact and is_keymap_exact(layer_kw)
    found: List[Value] = []
    for callee in funcs:
        if isinstance(callee, PartialV):
            found.append(
                PartialV(
                    func=callee.func,
                    args=cap_partial_args(callee.args + new_pos),
                    keywords=keymap_overlay(callee.keywords, layer_kw),
                    exact_kw=callee.exact_kw and layer_exact,
                )
            )
        else:
            found.append(
                PartialV(
                    func=callee,
                    args=cap_partial_args(new_pos),
                    keywords=layer_kw,
                    exact_kw=layer_exact,
                )
            )
    return normalize(frozenset(found))


def _pytest_main(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    for plugin in join(*iterated):
        if isinstance(plugin, Inst):
            for hook in sorted(pytest_hook_names()):
                for member in w.program.resolve_members(plugin.cls, hook):
                    w.invoke_member(PROTOCOL, member, plugin, node, detail="pytest.main")
    return external_instance(w.program.index.externals, name)


ExternalResult = Callable[["Walker", str, BoundCall, List[Values], ast.AST], Values]
_EXTERNAL_RESULTS: Dict[str, ExternalResult] = {
    "builtins.list": _collected,
    "builtins.tuple": _collected,
    "builtins.set": _collected,
    "builtins.frozenset": _collected,
    "builtins.dict": _dict,
    "collections.defaultdict": _defaultdict,
    "builtins.sorted": _collected,
    "builtins.sum": _summed,
    "builtins.any": _tested,
    "builtins.all": _tested,
    "builtins.enumerate": _enumerated,
    "builtins.zip": _zipped,
    "builtins.iter": _iter,
    "builtins.map": _map,
    "builtins.filter": _filter,
    "builtins.reversed": _reversed,
    "builtins.next": _next,
    "builtins.min": functools.partial(_pick, ast.Lt),
    "builtins.max": functools.partial(_pick, ast.Gt),
    "builtins.type": _type,
    "builtins.getattr": _getattr,
    "builtins.setattr": _setattr,
    "typing.cast": _cast,
    "dataclasses.replace": _replace,
    "functools.partial": _partial,
    "functools.reduce": _reduce,
    "pytest.main": _pytest_main,
}


# --- 容器方法整组批处理与下标写入 -----------------------------------------------------------------------


def _slot_const_key(slot: Slot) -> Optional[str]:
    """要求全部来源均为同一字符串字面量且无合成值时才提取常量键。"""
    if not slot.present or slot.absent or slot.has_synthetic or not slot.sources:
        return None
    keys: Set[str] = set()
    for src in slot.sources:
        if isinstance(src.expr, ast.Constant) and isinstance(src.expr.value, str):
            keys.add(src.expr.value)
        else:
            return None
    return next(iter(keys)) if len(keys) == 1 else None


def container_methods(
    w: Walker,
    receivers: Values,
    name: str,
    node: ast.AST,
    pack: CallPack,
    *,
    allow_strong: bool,
) -> Values:
    """整组容器接收者基于同一前态批处理：``d.copy()`` 汇合后单次写入，字典方法全走 ``Signature`` 绑定。"""
    dict_sites: List[Site] = [v for v in receivers if is_dict_site(v)]  # type: ignore[misc]
    other_containers = [v for v in receivers if not is_dict_site(v)]
    found: List[Values] = []
    if dict_sites:
        found.append(_dict_sites_method(w, receivers, dict_sites, name, node, pack, allow_strong=allow_strong))
    pos_vals = [item.slot.values for item in pack.pos]
    for value in other_containers:
        if isinstance(value, Site) and value.kind == "set" and name in _SET_KEY_REMOVALS and pos_vals:
            hash_keys(w, (value,), pos_vals[0], node)
        if name == "sort" and (isinstance(value, SeqT) or (isinstance(value, Site) and value.kind == "list")):
            _order(w, bind_call_pack(LIST_SORT.signature, pack), w.elements(value), ast.Lt, node)
        if isinstance(value, Site):
            found.append(_seq_site_method(w, value, name, pos_vals, node))
        elif isinstance(value, MapT):
            found.append(_mapt_method(w, value, name, node, pack))
        elif isinstance(value, SeqT):
            found.append(value.elems if name == "pop" else frozenset({value}) if name == "copy" else EMPTY)
    return join(*found)


def _mapt_method(w: Walker, value: MapT, name: str, node: ast.AST, pack: CallPack) -> Values:
    if name == "get":
        bound = bind_call_pack(DICT_GET.signature, pack)
        key_slot, dflt_slot = bound.slot("key"), bound.slot("default")
        if key_slot.is_bottom:
            return EMPTY
        hash_keys(w, (value,), key_slot.values, node)
        dflt_vals = join(dflt_slot.values, frozenset({NONE_VAL}) if dflt_slot.absent else EMPTY)
        return join(value.values, dflt_vals)
    if name == "pop":
        bound = bind_call_pack(DICT_POP.signature, pack)
        key_slot, dflt_slot = bound.slot("key"), bound.slot("default")
        if key_slot.is_bottom:
            return EMPTY
        hash_keys(w, (value,), key_slot.values, node)
        return join(value.values, dflt_slot.values) if dflt_slot.present else value.values
    if name == "setdefault":
        bound = bind_call_pack(DICT_SETDEFAULT.signature, pack)
        key_slot, dflt_slot = bound.slot("key"), bound.slot("default")
        if key_slot.is_bottom:
            return EMPTY
        hash_keys(w, (value,), key_slot.values, node)
        dflt_vals = join(dflt_slot.values, frozenset({NONE_VAL}) if dflt_slot.absent else EMPTY)
        return join(value.values, dflt_vals)
    if name == "popitem":
        return frozenset({Tup((value.keys, value.values))})
    return _mapping_result(name, value.keys, value.values)


def _seq_site_method(w: Walker, value: Site, name: str, pos_vals: List[Values], node: ast.AST) -> Values:
    elems = ("elems", value)
    if name in _LIST_ADD and pos_vals:
        add_elements(w, value, pos_vals[-1], node, mark_non_empty=True)
    elif name == "extend" and pos_vals:
        add_elements(w, value, w.iterate(pos_vals[0], node), node, mark_non_empty=True)
    elif value.kind == "set" and name == "update" and pos_vals:
        for other in pos_vals:
            add_elements(w, value, w.iterate(other, node), node, mark_non_empty=True)
    elif value.kind == "set" and name == "symmetric_difference_update" and pos_vals:
        add_elements(w, value, w.iterate(pos_vals[0], node), node, mark_non_empty=True)
    elif value.kind == "set" and name in _SET_FILTER_UPDATES and pos_vals:
        for other in pos_vals:
            w.protocol(w.iterate(other, node), HASH, node)
    elif name == "pop":
        return w.solver.read(elems)
    elif name == "copy":
        return frozenset({SeqT(w.solver.read(elems))})
    return EMPTY


def _lookup_slot(km: KeyMap, ckey: Optional[str]) -> Slot:
    if ckey is not None:
        return km.get(ckey)
    if km == KEYMAP_BOTTOM:
        return SLOT_BOTTOM
    vals = km.all_values()
    return Slot(present=bool(vals), absent=True, values=vals, has_synthetic=True)


def _dict_sites_method(
    w: Walker,
    all_receivers: Values,
    dict_sites: Sequence[Site],
    name: str,
    node: ast.AST,
    pack: CallPack,
    *,
    allow_strong: bool,
) -> Values:
    if name == "copy":
        merged_map = KEYMAP_BOTTOM
        merged_keys = EMPTY
        for site in dict_sites:
            merged_map = keymap_join(merged_map, dict_read_map(w, site))
            merged_keys = join(merged_keys, dict_read_keys(w, site))
        copied = new_container(w, node, "dict")
        init_dict_site(w, copied, merged_map, merged_keys)
        return frozenset({copied})
    if name == "get":
        bound = bind_call_pack(DICT_GET.signature, pack)
        key_slot, dflt_slot = bound.slot("key"), bound.slot("default")
        if key_slot.is_bottom:
            return EMPTY
        hash_keys(w, dict_sites, key_slot.values, node)
        ckey = _slot_const_key(key_slot)
        dflt_vals = join(dflt_slot.values, frozenset({NONE_VAL}) if dflt_slot.absent else EMPTY)
        results: List[Values] = []
        for site in dict_sites:
            slot = _lookup_slot(dict_read_map(w, site), ckey)
            if slot.is_bottom:
                continue
            results.append(join(slot.values, dflt_vals) if slot.absent else slot.values)
        return join(*results)
    if name == "pop":
        bound = bind_call_pack(DICT_POP.signature, pack)
        key_slot, dflt_slot = bound.slot("key"), bound.slot("default")
        if key_slot.is_bottom:
            return EMPTY
        hash_keys(w, dict_sites, key_slot.values, node)
        ckey = _slot_const_key(key_slot)
        results = []
        for site in dict_sites:
            slot = _lookup_slot(dict_read_map(w, site), ckey)
            dict_delete_key(w, site, ckey, strong=(allow_strong and can_strong_update(w, all_receivers, site)))
            if slot.is_bottom:
                continue
            results.append(join(slot.values, dflt_slot.values) if (dflt_slot.present and slot.absent) else slot.values)
        return join(*results)
    if name == "popitem":
        results = []
        for site in dict_sites:
            keys = dict_read_keys(w, site)
            vals = dict_read_map(w, site).all_values()
            results.append(frozenset({Tup((keys, vals))}))
            dict_delete_key(w, site, None, strong=(allow_strong and can_strong_update(w, all_receivers, site)))
        return join(*results)
    if name == "clear":
        for site in dict_sites:
            _dict_clear(w, site, strong=(allow_strong and can_strong_update(w, all_receivers, site)))
        return EMPTY
    if name == "setdefault":
        return _dict_sites_setdefault(w, all_receivers, dict_sites, node, pack, allow_strong=allow_strong)
    if name == "update":
        _dict_sites_update(w, all_receivers, dict_sites, node, pack, allow_strong=allow_strong)
        return EMPTY
    if name in ("keys", "values", "items"):
        return frozenset({DictView(name, frozenset(dict_sites))})
    return EMPTY


def _dict_sites_setdefault(
    w: Walker,
    all_receivers: Values,
    dict_sites: Sequence[Site],
    node: ast.AST,
    pack: CallPack,
    *,
    allow_strong: bool,
) -> Values:
    bound = bind_call_pack(DICT_SETDEFAULT.signature, pack)
    key_slot, dflt_slot = bound.slot("key"), bound.slot("default")
    if key_slot.is_bottom or dflt_slot.is_bottom:
        return EMPTY
    hash_keys(w, dict_sites, key_slot.values, node)
    ckey = _slot_const_key(key_slot)
    if dflt_slot.absent:
        dflt_eff = slot_join(
            Slot(
                present=dflt_slot.present,
                absent=False,
                values=dflt_slot.values,
                sources=dflt_slot.sources,
                has_synthetic=dflt_slot.has_synthetic,
                non_none=dflt_slot.non_none,
            ),
            slot_present(frozenset({NONE_VAL})),
        )
    else:
        dflt_eff = dflt_slot
    results: List[Values] = []
    for site in dict_sites:
        cur = dict_read_map(w, site)
        slot = _lookup_slot(cur, ckey)
        if slot.is_bottom:
            # 未就绪键槽禁止抢跑写入默认值或落入外写分支
            continue
        res_slot = slot_overlay(dflt_eff, slot)
        strong = allow_strong and can_strong_update(w, all_receivers, site)
        if site in w.dicts:
            before = w.dicts[site]
            if ckey is not None:
                entries = dict(before.mapping.entries)
                entries[ckey] = res_slot
                mutated = make_keymap(entries, before.mapping.default)
            else:
                mutated = keymap_overlay(before.mapping, keymap_from_unknown(dflt_eff.values))
            _update_local_dict(w, site, mutated, join(before.keys, key_slot.values), strong=strong)
        elif slot.absent:
            publish_dict_sites(w, res_slot.values)
            if ckey is not None:
                mut = make_keymap({ckey: res_slot}, SLOT_BOTTOM)
            else:
                mut = make_keymap(
                    {},
                    Slot(present=True, absent=False, values=dflt_eff.values, has_synthetic=True),
                )
            w.solver.write(("dict_mut_ext", site), frozenset({mut}))
            w.solver.write(("dict_keys_ext", site), key_slot.values)
        results.append(res_slot.values)
    return join(*results)


def _dict_sites_update(
    w: Walker,
    all_receivers: Values,
    dict_sites: Sequence[Site],
    node: ast.AST,
    pack: CallPack,
    *,
    allow_strong: bool,
) -> None:
    bound = bind_call_pack(DICT_UPDATE.signature, pack)
    m_slot = bound.slot("m")
    # 先基于前态统一解包位置映射实参；m_slot 未就绪时叠加 KEYMAP_BOTTOM 阻止抢跑读旧键
    pos_keys_list: List[Values] = []
    if m_slot.present:
        for source in m_slot.values:
            if isinstance(source, NoneVal):
                continue
            keys, _vals = mapping_items(w, source, node)
            w.protocol(keys, HASH, node)
            if keys:
                pos_keys_list.append(keys)
        pos_unpacked: KeyMap = unpack_mapping(w, m_slot.values, node)
    elif m_slot.is_bottom:
        pos_unpacked = KEYMAP_BOTTOM
    else:
        pos_unpacked = KEYMAP_EMPTY
    pos_keys = join(*pos_keys_list) if pos_keys_list else EMPTY
    kw_map = bound.var_kw_map
    for site in dict_sites:
        strong = allow_strong and can_strong_update(w, all_receivers, site)
        if site in w.dicts:
            before = w.dicts[site]
            cur = keymap_overlay(before.mapping, pos_unpacked)
            if m_slot.absent:
                cur = keymap_join(before.mapping, cur)
            if kw_map != KEYMAP_EMPTY:
                cur = keymap_overlay(cur, kw_map)
            _update_local_dict(w, site, cur, join(before.keys, pos_keys), strong=strong)
        else:
            if pos_keys:
                w.solver.write(("dict_keys_ext", site), pos_keys)
            if pos_unpacked != KEYMAP_BOTTOM and pos_unpacked != KEYMAP_EMPTY:
                publish_dict_sites(w, pos_unpacked.all_values())
                ext_pos = _ext_mut_keymap(pos_unpacked)
                if ext_pos != KEYMAP_BOTTOM:
                    w.solver.write(("dict_mut_ext", site), frozenset({ext_pos}))
            if kw_map != KEYMAP_EMPTY and kw_map != KEYMAP_BOTTOM:
                publish_dict_sites(w, kw_map.all_values())
                ext_kw = _ext_mut_keymap(kw_map)
                if ext_kw != KEYMAP_BOTTOM:
                    w.solver.write(("dict_mut_ext", site), frozenset({ext_kw}))


def add_elements(w: Walker, site: Site, values: Values, node: ast.AST, *, mark_non_empty: bool = False) -> None:
    publish_dict_sites(w, values)
    if values:
        w.local_seq_elems.setdefault(site, set()).update(values)
    w.solver.write(("elems", site), values)
    if mark_non_empty or values:
        w.solver.write_origins(("has_elem", site), frozenset({"1"}))
    if site.kind == "set":
        w.protocol(values, HASH, node)


def hash_keys(w: Walker, containers: Iterable[Value], keys: Values, node: ast.AST) -> None:
    if any(isinstance(value, MapT) or (isinstance(value, Site) and value.kind != "list") for value in containers):
        w.protocol(keys, HASH, node)


def _mapping_result(name: str, keys: Values, values: Values) -> Values:
    if name == "items":
        return frozenset({SeqT(frozenset({Tup((keys, values))}))})
    if name == "values":
        return frozenset({SeqT(values)})
    if name == "keys":
        return frozenset({SeqT(keys)})
    if name == "copy":
        return frozenset({MapT(keys, values)})
    return EMPTY


def _invoke_responder_slot(w: Walker, values: Values, slot: ResponderSlot, node: ast.AST) -> None:
    pack = library_pack([EMPTY for _argument in slot.arguments])
    response = invoke(w, values, node, pack)
    w.iterate(response, node)
    for chain in slot.finish:
        w.protocol(response, chain, node)


def _invoke_call_slots(w: Walker, owner: str, bound: BoundCall, node: ast.AST) -> None:
    for (slot_owner, param), slot in EXTERNAL_CALL_SLOTS.items():
        if slot_owner == owner:
            values = bound.values(param)
            if values:
                _invoke_responder_slot(w, values, slot, node)


def _invoke_external_init_slot(w: Walker, external_owner: str, node: ast.AST, pack: CallPack) -> None:
    init_symbol = f"{external_owner}.__init__"
    api = EXTERNAL_API.get(init_symbol)
    if api is not None:
        _invoke_call_slots(w, init_symbol, bind_call_pack(api.signature, pack, bound=True), node)


def external_slot_store(w: Walker, receivers: Values, name: str, values: Values, node: ast.AST) -> None:
    for (owner, attribute), slot in EXTERNAL_ATTRIBUTE_SLOTS.items():
        if attribute == name and any(owner in _external_ancestry(w, receiver) for receiver in receivers):
            _invoke_responder_slot(w, values, slot, node)


def _external_ancestry(w: Walker, receiver: Value) -> FrozenSet[str]:
    if isinstance(receiver, ExternalInst):
        return frozenset(w.program.index.externals.mro(receiver.symbol))
    if isinstance(receiver, Inst):
        return w.program.external_ancestry(receiver.cls)
    return frozenset()


def subscript_store(w: Walker, receivers: Values, target: ast.Subscript, values: Values) -> None:
    index = subscript_index(target)
    key = w.ev(index)
    w.protocol(receivers, (SUBSCRIPT_MEMBERS[ast.Store],), target, (key, values))
    hash_keys(w, (receiver for receiver in receivers if isinstance(receiver, MapT)), key, target)
    parent = w.parents[-2] if len(w.parents) >= 2 else None
    val_expr = parent.value if isinstance(parent, ast.Assign) else None
    vsrc = _dict_value_source(w, val_expr)
    non_none = expr_is_non_none(val_expr, values) if val_expr is not None else bool(values - {NONE_VAL})
    ckey = constant_key(index)
    for receiver in receivers:
        if is_dict_site(receiver):
            assert isinstance(receiver, Site)
            dict_write(
                w,
                receiver,
                ckey,
                key,
                values,
                target,
                strong=can_strong_update(w, receivers, receiver),
                value_source=vsrc,
                non_none=non_none,
            )
        elif isinstance(receiver, Site):
            add_elements(w, receiver, values, target, mark_non_empty=True)


def write_defaults(w: Walker, function: FunctionInfo) -> None:
    """默认实参在定义点求值存入 ``default_val_key``，仅在实际缺省绑定或函数逃逸时注入 ``param_key``。"""
    signature = function.signature
    assert signature is not None
    for name, default in signature.defaults.items():
        vals = w.ev(default)
        publish_dict_sites(w, vals)
        w.solver.write(default_val_key(function.qual, name), vals)
