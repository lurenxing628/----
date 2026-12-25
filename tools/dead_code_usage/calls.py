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
from .frames import PARAM_CALL_DEF, PARAM_CALL_NONE, DictState, NonlocalWrite, Snapshot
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
from .type_hints import annotation_values, runtime_type_values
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
    GenKey,
    Inst,
    KeyMap,
    LazyIter,
    MapT,
    Method,
    ModuleRef,
    NoneVal,
    PartialV,
    PosItem,
    SeqT,
    Site,
    Slot,
    SuperV,
    SyncSlot,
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

_EMPTY_SLOTS: FrozenSet[SyncSlot] = frozenset()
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
        "builtins.dict.fromkeys",
        "builtins.str.join",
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
_DICT_FROMKEYS_SIG = Signature(("iterable", "value"), 2, None, (), None, {}, True)
_STR_JOIN_SIG = Signature(("iterable",), 1, None, (), None, {}, True)
_STR_JOIN_UNBOUND_SIG = Signature(("self", "iterable"), 2, None, (), None, {}, True)
_JOIN_TEXT_BASES = frozenset({"builtins.str", "builtins.bytes", "builtins.bytearray"})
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


def _derive_data_slot(slot: SyncSlot, tag: str) -> Optional[SyncSlot]:
    """仅允许从原始 ``param`` 形参槽派生一层独立数据来源槽（杜绝嵌套派生）。"""
    if slot[0] != "param":
        return None
    return ("param_data", slot[1], f"{slot[2]}:{tag}")


def _derive_data_slots(slots: FrozenSet[SyncSlot], tag: str) -> FrozenSet[SyncSlot]:
    if not slots:
        return _EMPTY_SLOTS
    derived = {d for s in slots for d in (_derive_data_slot(s, tag),) if d is not None}
    return frozenset(derived) if derived else _EMPTY_SLOTS


def _gen_sync_slot(gen_key: GenKey) -> SyncSlot:
    rel, line, col, end_col = gen_key
    return ("gen", rel, f"{line}:{col}:{end_col}")


def _keymap_value_sync(km: KeyMap) -> FrozenSet[SyncSlot]:
    parts: Set[SyncSlot] = set()
    for _k, s in km.entries:
        if s.sync_slots:
            parts.update(s.sync_slots)
    if km.default.present and km.default.sync_slots:
        parts.update(km.default.sync_slots)
    return frozenset(parts) if parts else _EMPTY_SLOTS


def _sync_escaped_dict(w: Walker, site: Site, state: DictState) -> None:
    if state.mapping != KEYMAP_BOTTOM:
        publish_escaping_values(w, state.mapping.all_values())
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
                sync_slots=s.sync_slots,
            )
    default = (
        Slot(
            present=True,
            absent=False,
            values=km.default.values,
            sources=km.default.sources,
            has_synthetic=km.default.has_synthetic,
            non_none=km.default.non_none,
            sync_slots=km.default.sync_slots,
        )
        if km.default.present
        else SLOT_BOTTOM
    )
    return make_keymap(entries, default)


def _respond_genexp_escape(
    w: Walker,
    lazy: LazyIter,
    target_slot: Optional[SyncSlot],
    src_slots: FrozenSet[SyncSlot],
    seen_gens: Set[Tuple[GenKey, Optional[SyncSlot]]],
) -> None:
    gen_key = lazy.gen_key
    if gen_key is None:
        return
    demand_tag: object = target_slot if target_slot is not None else ("escape", gen_key)
    if not w.solver.read_origins(("gen_demand", demand_tag, gen_key)):
        return
    dedup = (gen_key, target_slot)
    if dedup in seen_gens:
        return
    seen_gens.add(dedup)
    local_node = w.local_gen_nodes.get(gen_key)
    if local_node is not None:
        produced = w.eval_genexp_body(local_node, lazy.arg_slots[0], _EMPTY_SLOTS)
        if produced.present:
            w.solver.write_origins(("gen_state", gen_key), frozenset({"present"}))
        if produced.absent:
            w.solver.write_origins(("gen_state", gen_key), frozenset({"absent"}))
        if produced.values:
            w.solver.write(("gen_elems", gen_key), produced.values)
            publish_escaping_values(w, produced.values)
            _sync_slot_param(w, _gen_sync_slot(gen_key), produced.values, produced.sync_slots)
    elif src_slots:
        for s in src_slots:
            w.solver.write_origins(("gen_demand", s, gen_key), frozenset({"1"}))
    else:
        w.solver.write_origins(("gen_demand", ("escape", gen_key), gen_key), frozenset({"1"}))


def publish_escaping_values(
    w: Walker,
    values: Values,
    *,
    target_slot: Optional[SyncSlot] = None,
    src_slots: FrozenSet[SyncSlot] = _EMPTY_SLOTS,
) -> None:
    """将即将离开当前单元的局部字典快照发布至 ``Solver``，并在真实传出点按需响应/转发跨单元生成器消费需求。"""
    if not values:
        return
    if (
        not w.dicts
        and not w.local_gen_nodes
        and not w.local_created_seq_sites
        and not any(isinstance(v, (LazyIter, PartialV, Tup)) for v in values)
    ):
        return
    pending: List[Tuple[Value, Optional[SyncSlot], FrozenSet[SyncSlot]]] = [(v, target_slot, src_slots) for v in values]
    seen_dicts: Set[Site] = set()
    seen_vals: Set[Tuple[Value, Optional[SyncSlot]]] = set()
    seen_gens: Set[Tuple[GenKey, Optional[SyncSlot]]] = set()
    while pending:
        val, cur_target, cur_src = pending.pop()
        if is_dict_site(val):
            assert isinstance(val, Site)
            if val in w.dicts and val not in seen_dicts:
                seen_dicts.add(val)
                st = w.dicts[val]
                if not st.escaped:
                    st = DictState(st.mapping, st.keys, escaped=True, summary=st.summary)
                    w.dicts[val] = st
                if st.mapping != KEYMAP_BOTTOM:
                    w.solver.write(("dict_state", val), frozenset({st.mapping}))
                if st.keys:
                    w.solver.write(("dict_keys", val), st.keys)
                for sub_v in st.mapping.all_values():
                    pending.append((sub_v, cur_target, cur_src))
            continue
        vkey = (val, cur_target)
        if vkey in seen_vals:
            continue
        seen_vals.add(vkey)
        if isinstance(val, LazyIter):
            if val.op == "genexp":
                _respond_genexp_escape(w, val, cur_target, cur_src, seen_gens)
                continue
            for sub_v in val.func_slot.values:
                pending.append((sub_v, cur_target, cur_src))
            for idx, aslot in enumerate(val.arg_slots):
                tag = f"a:{idx}"
                sub_target = _derive_data_slot(cur_target, tag) if cur_target is not None else None
                sub_src = aslot.sync_slots | _derive_data_slots(cur_src, tag)
                for sub_v in aslot.values:
                    pending.append((sub_v, sub_target, sub_src))
        elif isinstance(val, PartialV):
            pending.append((val.func, cur_target, cur_src))
            for idx, arg in enumerate(val.args):
                tag = f"p:{idx}"
                sub_target = _derive_data_slot(cur_target, tag) if cur_target is not None else None
                sub_src = arg.slot.sync_slots | _derive_data_slots(cur_src, tag)
                for sub_v in arg.slot.values:
                    pending.append((sub_v, sub_target, sub_src))
            for k, kslot in val.keywords.entries:
                tag = f"k:{k}"
                sub_target = _derive_data_slot(cur_target, tag) if cur_target is not None else None
                sub_src = kslot.sync_slots | _derive_data_slots(cur_src, tag)
                for sub_v in kslot.values:
                    pending.append((sub_v, sub_target, sub_src))
            if val.keywords.default.present:
                sub_target = _derive_data_slot(cur_target, "k:*") if cur_target is not None else None
                sub_src = val.keywords.default.sync_slots | _derive_data_slots(cur_src, "k:*")
                for sub_v in val.keywords.default.values:
                    pending.append((sub_v, sub_target, sub_src))
        elif isinstance(val, Tup):
            has_slots = len(val.slots) == len(val.items)
            for idx, item in enumerate(val.items):
                item_src = cur_src | (val.slots[idx].sync_slots if has_slots else _EMPTY_SLOTS)
                for sub_v in item:
                    pending.append((sub_v, cur_target, item_src))
        elif isinstance(val, SeqT):
            for sub_v in val.elems:
                pending.append((sub_v, cur_target, cur_src))
        elif isinstance(val, Site):
            if val in w.local_created_seq_sites:
                w.escaped_seq_sites.add(val)
            local_elems = w.local_seq_elems.get(val)
            if local_elems:
                seq_src = cur_src | frozenset(w.local_seq_sync.get(val, ()))
                for sub_v in local_elems:
                    pending.append((sub_v, cur_target, seq_src))
        elif isinstance(val, KeyMap):
            for _k, s in val.entries:
                for sub_v in s.values:
                    pending.append((sub_v, cur_target, cur_src | s.sync_slots))
            if val.default.present:
                for sub_v in val.default.values:
                    pending.append((sub_v, cur_target, cur_src | val.default.sync_slots))
        elif isinstance(val, ContainerMethod):
            for sub_v in val.receivers:
                pending.append((sub_v, cur_target, cur_src))
        elif isinstance(val, DictView):
            for sub_v in val.sites:
                pending.append((sub_v, cur_target, cur_src))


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


_LEAF_NO_SYNC = (NoneVal, ExternalInst, ExternalRef, ClassObj, ModuleRef, SuperV, CallableT)


def values_need_sync(w: Walker, values: Values) -> bool:
    """仅当值集实际包含仓内可调用对象、组合对象、惰性迭代器或持有它们的容器/实例时才保留 ``sync_slots``。"""
    if not values:
        return False
    if len(values) == 1:
        single = next(iter(values))
        if isinstance(single, (Func, Method, PartialV, LazyIter)):
            return True
        if isinstance(single, _LEAF_NO_SYNC):
            return False
    elif all(isinstance(v, _LEAF_NO_SYNC) for v in values):
        return False
    pending: List[Value] = list(values)
    seen: Set[Value] = set()
    while pending:
        val = pending.pop()
        if val in seen:
            continue
        seen.add(val)
        if isinstance(val, (Func, Method, PartialV, LazyIter)):
            return True
        if isinstance(val, Tup):
            for item in val.items:
                pending.extend(item)
        elif isinstance(val, SeqT):
            pending.extend(val.elems)
        elif isinstance(val, MapT):
            pending.extend(val.values)
        elif isinstance(val, KeyMap):
            pending.extend(val.all_values())
        elif isinstance(val, ContainerMethod):
            pending.extend(val.receivers)
        elif isinstance(val, DictView):
            pending.extend(val.sites)
        elif is_dict_site(val):
            assert isinstance(val, Site)
            local_st = w.dicts.get(val)
            if local_st is not None:
                pending.extend(local_st.mapping.all_values())
            for key_kind in ("dict_state", "dict_mut_ext"):
                for km in w.solver.values.get((key_kind, val), EMPTY):
                    if isinstance(km, KeyMap):
                        pending.extend(km.all_values())
        elif isinstance(val, Site):
            local_elems = w.local_seq_elems.get(val)
            if local_elems:
                pending.extend(local_elems)
            solver_elems = w.solver.values.get(("elems", val), EMPTY)
            if solver_elems:
                pending.extend(solver_elems)
        elif isinstance(val, Inst):
            if w.inst_field_funcs.get(val.cls):
                return True
            for member in w.program.resolve_members(val.cls, "__call__"):
                if member.kind in (METHOD, STATIC, CLASSMETHOD) and member.function is not None:
                    return True
            for owner in w.program.all_mro_owners(val.cls):
                if owner in w.program.classes and w.solver.origins.get(("held", owner)):
                    return True
    return False


def _filter_sync(w: Walker, values: Values, slots: FrozenSet[SyncSlot]) -> FrozenSet[SyncSlot]:
    return slots if (slots and values_need_sync(w, values)) else _EMPTY_SLOTS


def _attach_keymap_sync(w: Walker, km: KeyMap, extra: FrozenSet[SyncSlot]) -> KeyMap:
    if not extra or km == KEYMAP_BOTTOM or km == KEYMAP_EMPTY:
        return km
    entries: Dict[str, Slot] = {}
    changed = False
    for k, s in km.entries:
        if values_need_sync(w, s.values) and not (extra <= s.sync_slots):
            entries[k] = _attach_slot_sync(s, extra)
            changed = True
        else:
            entries[k] = s
    d = km.default
    if d.present and values_need_sync(w, d.values) and not (extra <= d.sync_slots):
        default = _attach_slot_sync(d, extra)
        changed = True
    else:
        default = d
    return make_keymap(entries, default) if changed else km


def unpack_mapping(
    w: Walker,
    sources: Values,
    node: ast.AST,
    *,
    iter_sync_slots: FrozenSet[SyncSlot],
) -> KeyMap:
    """将任意映射值集解包为统一单调 ``KeyMap``；未就绪时返回 ``KEYMAP_BOTTOM``。"""
    real = [s for s in sources if not isinstance(s, NoneVal)]
    if not real:
        return KEYMAP_BOTTOM
    result = KEYMAP_BOTTOM
    for source in real:
        if is_dict_site(source):
            assert isinstance(source, Site)
            km = _attach_keymap_sync(w, dict_read_map(w, source), iter_sync_slots)
        elif isinstance(source, MapT):
            km = keymap_from_unknown(source.values, sync_slots=iter_sync_slots)
        else:
            _keys, vals, val_sync = _mapping_items_sync(w, source, node, iter_sync_slots=iter_sync_slots)
            km = keymap_from_unknown(vals, sync_slots=val_sync)
        result = keymap_join(result, km)
    return result


def _mapping_items_sync(
    w: Walker,
    source: Value,
    node: ast.AST,
    *,
    iter_sync_slots: FrozenSet[SyncSlot],
) -> Tuple[Values, Values, FrozenSet[SyncSlot]]:
    if is_dict_site(source):
        assert isinstance(source, Site)
        km = dict_read_map(w, source)
        return dict_read_keys(w, source), km.all_values(), iter_sync_slots | _keymap_value_sync(km)
    if isinstance(source, MapT):
        return source.keys, source.values, iter_sync_slots
    single = frozenset({source})
    if isinstance(source, Inst) and w.program.resolve_members(source.cls, "keys"):
        keys = w.iterate(w.protocol(single, ("keys",), node), node, iter_sync_slots=iter_sync_slots)
        return keys, w.protocol(single, (SUBSCRIPT_MEMBERS[ast.Load],), node, (keys,)), iter_sync_slots
    keys_found: List[Values] = []
    values_found: List[Values] = []
    pairs, pair_sync = w.iterate_sync(single, node, iter_sync_slots=iter_sync_slots)
    val_sync: Set[SyncSlot] = set(pair_sync)
    for pair in pairs:
        if isinstance(pair, Tup) and len(pair.items) == 2:
            keys_found.append(pair.items[0])
            values_found.append(pair.items[1])
            if len(pair.slots) == 2 and pair.slots[1].sync_slots:
                val_sync.update(pair.slots[1].sync_slots)
        else:
            items = w.elements(pair)
            keys_found.append(items)
            values_found.append(items)
    return join(*keys_found), join(*values_found), (frozenset(val_sync) if val_sync else _EMPTY_SLOTS)


def mapping_items(
    w: Walker,
    source: Value,
    node: ast.AST,
    *,
    iter_sync_slots: FrozenSet[SyncSlot],
) -> Tuple[Values, Values]:
    keys, vals, _sync = _mapping_items_sync(w, source, node, iter_sync_slots=iter_sync_slots)
    return keys, vals


def _overlay_spread_into(
    w: Walker,
    cur_map: KeyMap,
    sources: Values,
    node: ast.AST,
    all_keys: List[Values],
    *,
    iter_sync_slots: FrozenSet[SyncSlot],
) -> KeyMap:
    for source in sources:
        if isinstance(source, NoneVal):
            continue
        keys, _vals = mapping_items(w, source, node, iter_sync_slots=iter_sync_slots)
        w.protocol(keys, HASH, node)
        if keys:
            all_keys.append(keys)
    return keymap_overlay(cur_map, unpack_mapping(w, sources, node, iter_sync_slots=iter_sync_slots))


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
            svals, ssync = w.ev_sync(value)
            cur_map = _overlay_spread_into(w, cur_map, svals, node, all_keys, iter_sync_slots=ssync)
            continue
        kvals = w.ev(key)
        vvals, vsync = w.ev_sync(value)
        vsync = _filter_sync(w, vvals, vsync)
        w.protocol(kvals, HASH, node)
        if kvals:
            all_keys.append(kvals)
        ckey = constant_key(key)
        if ckey is not None:
            entry = make_keymap(
                {
                    ckey: slot_present(
                        vvals,
                        source=_dict_value_source(w, value),
                        non_none=expr_is_non_none(value, vvals),
                        sync_slots=vsync,
                    )
                },
                SLOT_ABSENT,
            )
            cur_map = keymap_overlay(cur_map, entry)
        else:
            cur_map = keymap_overlay(cur_map, keymap_from_unknown(vvals, sync_slots=vsync))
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
    value_source: Optional[ArgSource],
    non_none: bool,
    sync_slots: FrozenSet[SyncSlot],
) -> None:
    """向字典写入键值：局部满足强更新条件强覆盖，否则弱更新；逃逸态增量同步；外写未触碰键保 ``SLOT_BOTTOM``。"""
    w.protocol(keys, HASH, node)
    sync_slots = _filter_sync(w, values, sync_slots)
    if site in w.dicts:
        before = w.dicts[site]
        if ckey is not None:
            entry = make_keymap(
                {ckey: slot_present(values, source=value_source, non_none=non_none, sync_slots=sync_slots)},
                SLOT_ABSENT,
            )
            mutated = keymap_overlay(before.mapping, entry)
        else:
            mutated = keymap_overlay(before.mapping, keymap_from_unknown(values, sync_slots=sync_slots))
        _update_local_dict(w, site, mutated, join(before.keys, keys), strong=strong)
        return
    publish_escaping_values(w, values)
    if ckey is not None:
        mut = make_keymap(
            {ckey: slot_present(values, source=value_source, non_none=non_none, sync_slots=sync_slots)},
            SLOT_BOTTOM,
        )
    else:
        mut = make_keymap(
            {},
            Slot(
                present=True,
                absent=False,
                values=values,
                sources=frozenset(),
                has_synthetic=True,
                non_none=non_none,
                sync_slots=sync_slots,
            ),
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


def evaluate_call_sync(w: Walker, node: ast.Call) -> Tuple[Values, FrozenSet[SyncSlot]]:
    func = node.func
    if isinstance(func, ast.Name) and func.id == "super" and w.frame.scope.binding_scope("super") is None:
        return _super(w, node), _EMPTY_SLOTS
    if isinstance(func, ast.Attribute):
        w.parents.append(func)
        receivers, recv_slots = w.ev_sync(func.value)
        callees, callee_slots = w.attribute_load_sync(receivers, recv_slots, func.attr, func, callee=True)
        w.parents.pop()
        pack = _evaluate_pack(w, node)
        if func.attr == "join" and not callees and _is_text_join_receiver(w, func.value, receivers):
            bound_join = bind_call_pack(_STR_JOIN_SIG, pack)
            iter_slot = bound_join.slot("iterable")
            if iter_slot.present:
                w.iterate(iter_slot.values, node, iter_sync_slots=iter_slot.sync_slots)
            return EMPTY, _EMPTY_SLOTS
        if func.attr == "__init__":
            for value in receivers:
                if isinstance(value, SuperV):
                    _super_init(w, value, node, pack)
        return invoke_sync(
            w,
            callees,
            node,
            pack,
            sync_slots=callee_slots,
            recv_sync_slots=recv_slots,
        )
    callees, callee_slots = w.ev_sync(func, callee=True)
    p_aliases = w.expr_param_aliases(func)
    pack = _evaluate_pack(w, node)
    if p_aliases:
        w.may_called_params.update(p_aliases)
        if len(p_aliases) == 1:
            w.def_called_params = w.def_called_params | p_aliases
    return invoke_sync(w, callees, node, pack, sync_slots=callee_slots)


def eval_pos_items(w: Walker, exprs_seq: Sequence[ast.expr]) -> Tuple[PosItem, ...]:
    """``Call.args`` 与 ``Tuple.elts`` 共用的位置实参求值与星号展开项构造。"""
    scope_id = id(w.frame.scope.node)
    items: List[PosItem] = []
    for expr in exprs_seq:
        if isinstance(expr, ast.Starred):
            items.append(_eval_starred_arg(w, expr))
        else:
            vals, sync = w.ev_sync(expr)
            items.append(
                PosItem(
                    slot_present(
                        vals,
                        source=ArgSource(w.rel, scope_id, expr),
                        non_none=expr_is_non_none(expr, vals),
                        sync_slots=_filter_sync(w, vals, sync),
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
            vals, sync = w.ev_sync(kw.value)
            entry = make_keymap(
                {
                    kw.arg: slot_present(
                        vals,
                        source=ArgSource(w.rel, scope_id, kw.value),
                        non_none=expr_is_non_none(kw.value, vals),
                        sync_slots=_filter_sync(w, vals, sync),
                    )
                },
                SLOT_ABSENT,
            )
            kw_map, dup = keymap_combine(kw_map, entry)
            same_layer_dup = same_layer_dup or dup
        else:
            direct_kw_spread = True
            kvals, ksync = w.ev_sync(kw.value)
            unpacked = unpack_mapping(w, kvals, node, iter_sync_slots=ksync)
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


def _attach_slot_sync(slot: Slot, extra: FrozenSet[SyncSlot]) -> Slot:
    if not extra or extra <= slot.sync_slots:
        return slot
    return Slot(
        present=slot.present,
        absent=slot.absent,
        values=slot.values,
        sources=slot.sources,
        has_synthetic=slot.has_synthetic,
        non_none=slot.non_none,
        sync_slots=slot.sync_slots | extra,
    )


def _eval_starred_arg(w: Walker, arg: ast.Starred) -> PosItem:
    raw, raw_sync = w.ev_sync(arg.value)
    real = [v for v in raw if not isinstance(v, NoneVal)]
    if not real:
        return PosItem(SLOT_BOTTOM, starred=True, tuple_variants=())
    if all(isinstance(v, Tup) for v in real) and len(real) <= MAX_PARTIAL_ARGS:
        variants: List[Tuple[Slot, ...]] = []
        all_elems: List[Values] = []
        all_sync: Set[SyncSlot] = set(raw_sync)
        for tup in real:
            assert isinstance(tup, Tup)
            if len(tup.slots) == len(tup.items):
                row = tuple(_attach_slot_sync(s, raw_sync) for s in tup.slots)
            else:
                row = tuple(slot_present(it, sync_slots=raw_sync) for it in tup.items)
            for s in row:
                all_sync.update(s.sync_slots)
            variants.append(row)
            all_elems.extend(tup.items)
        return PosItem(
            slot_present(join(*all_elems), sync_slots=frozenset(all_sync) if all_sync else _EMPTY_SLOTS),
            starred=True,
            tuple_variants=tuple(variants),
        )
    iter_vals, iter_sync = w.iterate_sync(raw, arg, iter_sync_slots=raw_sync)
    return PosItem(
        slot_present(iter_vals, sync_slots=iter_sync),
        starred=True,
        tuple_variants=None,
    )


def _is_text_join_receiver(w: Walker, expr: ast.expr, receivers: Values) -> bool:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, (str, bytes)):
        return True
    real = receivers - {NONE_VAL}
    return bool(real) and all(
        isinstance(v, ExternalInst) and bool(set(w.program.index.externals.mro(v.symbol)) & _JOIN_TEXT_BASES)
        for v in real
    )


def _invoke_one_sync(
    w: Walker,
    callee: Value,
    node: ast.AST,
    pack: CallPack,
    *,
    allow_strong: bool,
    sync_slots: FrozenSet[SyncSlot],
    recv_sync_slots: FrozenSet[SyncSlot],
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    if isinstance(callee, Func):
        return (
            call_function(
                w,
                w.program.by_qual[callee.qual],
                node,
                pack,
                None,
                allow_strong=allow_strong,
                sync_slots=sync_slots,
            ),
            _EMPTY_SLOTS,
        )
    if isinstance(callee, Method):
        return (
            call_function(
                w,
                w.program.by_qual[callee.qual],
                node,
                pack,
                callee.receiver,
                allow_strong=allow_strong,
                sync_slots=sync_slots,
                recv_sync_slots=recv_sync_slots,
            ),
            _EMPTY_SLOTS,
        )
    if isinstance(callee, ContainerMethod):
        return container_methods_sync(
            w,
            callee.receivers,
            callee.name,
            node,
            pack,
            allow_strong=(allow_strong and callee.only_receiver),
            recv_sync_slots=recv_sync_slots,
        )
    if isinstance(callee, ClassObj):
        return construct(w, callee.cls, node, pack), _EMPTY_SLOTS
    if isinstance(callee, Inst):
        members = w.program.resolve_members(callee.cls, "__call__")
        sub_strong = allow_strong and len(members) == 1
        return (
            join(
                *(
                    invoke_member(
                        w,
                        m,
                        callee,
                        node,
                        pack,
                        CALL,
                        allow_strong=sub_strong,
                        sync_slots=sync_slots,
                        recv_sync_slots=sync_slots,
                    )
                    for m in members
                )
            ),
            _EMPTY_SLOTS,
        )
    if isinstance(callee, ExternalRef):
        return _external_call_sync(w, callee.name, node, pack)
    if isinstance(callee, PartialV):
        return _invoke_partial_sync(w, callee, node, pack, allow_strong=allow_strong, sync_slots=sync_slots)
    if isinstance(callee, CallableT):
        w.mark_escaped_values(_pack_all_values(pack))
        return callee.returns, _EMPTY_SLOTS
    return EMPTY, _EMPTY_SLOTS


def invoke_sync(
    w: Walker,
    callees: Values,
    node: ast.AST,
    pack: CallPack,
    *,
    allow_strong: bool = True,
    sync_slots: FrozenSet[SyncSlot] = _EMPTY_SLOTS,
    recv_sync_slots: FrozenSet[SyncSlot] = _EMPTY_SLOTS,
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    if not callees:
        return EMPTY, _EMPTY_SLOTS
    if len(callees) == 1:
        return _invoke_one_sync(
            w,
            next(iter(callees)),
            node,
            pack,
            allow_strong=allow_strong,
            sync_slots=sync_slots,
            recv_sync_slots=recv_sync_slots,
        )
    need_fork = bool(w.dicts) or w.has_nonlocal_targets()
    found: List[Values] = []
    out_slots: Set[SyncSlot] = set()
    if need_fork:
        before = w.snapshot()
        snaps: List[Snapshot] = []
        for callee in callees:
            w.restore(before)
            val, sl = _invoke_one_sync(
                w,
                callee,
                node,
                pack,
                allow_strong=False,
                sync_slots=sync_slots,
                recv_sync_slots=recv_sync_slots,
            )
            found.append(val)
            if sl:
                out_slots.update(sl)
            snaps.append(w.snapshot())
        w.apply_merged(*snaps)
    else:
        for callee in callees:
            val, sl = _invoke_one_sync(
                w,
                callee,
                node,
                pack,
                allow_strong=False,
                sync_slots=sync_slots,
                recv_sync_slots=recv_sync_slots,
            )
            found.append(val)
            if sl:
                out_slots.update(sl)
    return join(*found), (frozenset(out_slots) if out_slots else _EMPTY_SLOTS)


def invoke(
    w: Walker,
    callees: Values,
    node: ast.AST,
    pack: CallPack,
    *,
    allow_strong: bool = True,
    sync_slots: FrozenSet[SyncSlot] = _EMPTY_SLOTS,
) -> Values:
    return invoke_sync(
        w,
        callees,
        node,
        pack,
        allow_strong=allow_strong,
        sync_slots=sync_slots,
    )[0]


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
    sync_slots: FrozenSet[SyncSlot] = frozenset(),
    recv_sync_slots: FrozenSet[SyncSlot] = frozenset(),
) -> Values:
    """统一的成员接收者绑定与调用入口（``Walker.invoke_member``、``__call__`` 与 ``__init__`` 共用）。"""
    if member.function is None:
        return EMPTY
    if member.kind == STATIC:
        return call_function(
            w, member.function, node, pack, None, kind, detail=detail, allow_strong=allow_strong, sync_slots=sync_slots
        )
    if member.kind == CLASSMETHOD:
        assert isinstance(receiver, (Inst, ClassObj))
        return call_function(
            w,
            member.function,
            node,
            pack,
            ClassObj(receiver.cls),
            kind,
            detail=detail,
            allow_strong=allow_strong,
            sync_slots=sync_slots,
            recv_sync_slots=recv_sync_slots,
        )
    if member.kind == METHOD:
        return call_function(
            w,
            member.function,
            node,
            pack,
            receiver,
            kind,
            detail=detail,
            allow_strong=allow_strong,
            sync_slots=sync_slots,
            recv_sync_slots=recv_sync_slots,
        )
    return EMPTY


def _attach_partial_sync(
    args: Tuple[PosItem, ...],
    keywords: KeyMap,
    extra: FrozenSet[SyncSlot],
) -> Tuple[Tuple[PosItem, ...], KeyMap]:
    if not extra:
        return args, keywords
    new_args: List[PosItem] = []
    for idx, item in enumerate(args):
        pos_extra = _derive_data_slots(extra, f"p:{idx}")
        new_slot = _attach_slot_sync(item.slot, pos_extra)
        if item.tuple_variants is not None:
            new_variants: Optional[Tuple[Tuple[Slot, ...], ...]] = tuple(
                tuple(_attach_slot_sync(s, pos_extra) for s in row) for row in item.tuple_variants
            )
        else:
            new_variants = None
        new_args.append(PosItem(new_slot, item.starred, new_variants))
    kw_entries: Dict[str, Slot] = {}
    for k, s in keywords.entries:
        kw_entries[k] = _attach_slot_sync(s, _derive_data_slots(extra, f"k:{k}"))
    kw_default = (
        _attach_slot_sync(keywords.default, _derive_data_slots(extra, "k:*"))
        if keywords.default.present
        else keywords.default
    )
    return tuple(new_args), make_keymap(kw_entries, kw_default)


def _invoke_partial_sync(
    w: Walker,
    partial_val: PartialV,
    node: ast.AST,
    pack: CallPack,
    *,
    allow_strong: bool,
    sync_slots: FrozenSet[SyncSlot] = _EMPTY_SLOTS,
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    early_args, early_kw = _attach_partial_sync(partial_val.args, partial_val.keywords, sync_slots)
    merged = merge_call_pack(early_args, early_kw, partial_val.exact_kw, pack)
    eff_sync = sync_slots | partial_val.func_sync_slots
    return invoke_sync(w, frozenset({partial_val.func}), node, merged, allow_strong=allow_strong, sync_slots=eff_sync)


def _apply_nonlocal_effects(w: Walker, effects: Dict[Tuple[int, str], NonlocalWrite], *, allow_strong: bool) -> None:
    active_by_scope = {id(frame.scope.node): frame for frame in w.frames}
    for (scope_id, name), eff in effects.items():
        frame = active_by_scope.get(scope_id)
        if frame is not None:
            if eff.definite and allow_strong:
                frame.names[name] = eff.values
                frame.sync_slots.pop(name, None)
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
    sync_slots: FrozenSet[SyncSlot] = _EMPTY_SLOTS,
    recv_sync_slots: FrozenSet[SyncSlot] = _EMPTY_SLOTS,
) -> Values:
    signature = function.signature
    assert signature is not None
    recv_slot = slot_present(frozenset({receiver}), sync_slots=recv_sync_slots) if receiver is not None else None
    bound = bind_call_pack(signature, pack, receiver=recv_slot)
    w.record(kind, function.qual, node, binding=bound.binding if kind in (CALL, CONSTRUCTOR) else None, detail=detail)
    if isinstance(receiver, (Inst, ClassObj)) and function.owner is not None and function.kind in (METHOD, CLASSMETHOD):
        for anc in w.program.resolve_members(receiver.cls, function.name, start_after=function.owner.cid):
            if anc.function is not None and anc.function.is_abstract_interface:
                w.record(PROTOCOL, anc.function.qual, node, detail="abstract_override")
    supplied = False
    if sync_slots:
        fn_set = frozenset({function.qual})
        for slot in sync_slots:
            w.solver.write_origins(("demand", slot), fn_set)
        for slot in sync_slots:
            if function.qual in w.solver.read_origins(("supply", slot)):
                supplied = True
                break
    if not supplied:
        w.deliver_free_vars(function)
    pass_arguments(w, function, bound)
    nl_out = w.solver.read_nonlocal_out(function.qual)
    if nl_out:
        _apply_nonlocal_effects(w, nl_out, allow_strong=allow_strong)
    _propagate_sync_param_nonlocal(w, function, bound, allow_strong=allow_strong)
    return w.solver.read(return_key(function.qual))


def _collect_nested_src_slots(
    w: Walker,
    values: Values,
    top_slots: FrozenSet[SyncSlot],
    needed: Set[str],
) -> Dict[str, Set[SyncSlot]]:
    """仅在 ``demand`` 命中后按具体 callable 精确归属各内嵌槽来源，杜绝复合容器串槽。"""
    per_qual: Dict[str, Set[SyncSlot]] = {q: set(top_slots) for q in needed}

    def attach(sub_vals: Values, extra: FrozenSet[SyncSlot]) -> None:
        if not extra or not sub_vals:
            return
        hit = needed & w.extract_sync_callables(sub_vals, subscribe=False)
        for q in hit:
            per_qual[q].update(extra)

    pending: List[Value] = list(values)
    seen: Set[Value] = set()
    while pending:
        val = pending.pop()
        if val in seen:
            continue
        seen.add(val)
        if isinstance(val, Tup):
            if len(val.slots) == len(val.items):
                for s in val.slots:
                    attach(s.values, s.sync_slots)
            for item in val.items:
                pending.extend(item)
        elif isinstance(val, PartialV):
            attach(frozenset({val.func}), val.func_sync_slots)
            pending.append(val.func)
        elif isinstance(val, LazyIter):
            attach(val.func_slot.values, val.func_slot.sync_slots)
            pending.extend(val.func_slot.values)
        elif isinstance(val, KeyMap):
            for _k, s in val.entries:
                attach(s.values, s.sync_slots)
                pending.extend(s.values)
            if val.default.present:
                attach(val.default.values, val.default.sync_slots)
                pending.extend(val.default.values)
        elif is_dict_site(val):
            assert isinstance(val, Site)
            local_st = w.dicts.get(val)
            if local_st is not None:
                pending.append(local_st.mapping)
            for key_kind in ("dict_state", "dict_mut_ext"):
                for km in w.solver.values.get((key_kind, val), EMPTY):
                    if isinstance(km, KeyMap):
                        pending.append(km)
        elif isinstance(val, Site):
            local_ss = w.local_seq_sync.get(val)
            if local_ss:
                attach(frozenset({val}), frozenset(local_ss))
            local_elems = w.local_seq_elems.get(val)
            if local_elems:
                pending.extend(local_elems)
        elif isinstance(val, Inst):
            local_is = w.local_inst_sync.get(val.cls)
            if local_is:
                attach(frozenset({val}), frozenset(local_is))
    return per_qual


_COMPOUND_CARRIER_TYPES = (PartialV, LazyIter, Tup, SeqT, KeyMap, Site, DictView)


def _sync_compound_data_slots(
    w: Walker,
    dst_slot: SyncSlot,
    values: Values,
    src_slots: FrozenSet[SyncSlot],
) -> None:
    """在真实形参边界为 ``PartialV`` / ``LazyIter`` 内嵌数据建立有限独立来源槽（仅从 ``param`` 派生一次）。"""
    if dst_slot[0] != "param":
        return
    pending: List[Tuple[Value, FrozenSet[SyncSlot]]] = [(v, src_slots) for v in values]
    seen: Set[Value] = set()
    while pending:
        val, cur_src = pending.pop()
        if val in seen:
            continue
        seen.add(val)
        if isinstance(val, PartialV):
            for idx, arg in enumerate(val.args):
                if arg.slot.values:
                    tag = f"p:{idx}"
                    sub_dst = _derive_data_slot(dst_slot, tag)
                    assert sub_dst is not None
                    sub_src = arg.slot.sync_slots | _derive_data_slots(cur_src, tag)
                    _sync_slot_param(w, sub_dst, arg.slot.values, sub_src)
            for k, kslot in val.keywords.entries:
                if kslot.values:
                    tag = f"k:{k}"
                    sub_dst = _derive_data_slot(dst_slot, tag)
                    assert sub_dst is not None
                    sub_src = kslot.sync_slots | _derive_data_slots(cur_src, tag)
                    _sync_slot_param(w, sub_dst, kslot.values, sub_src)
            if val.keywords.default.present and val.keywords.default.values:
                sub_dst = _derive_data_slot(dst_slot, "k:*")
                assert sub_dst is not None
                sub_src = val.keywords.default.sync_slots | _derive_data_slots(cur_src, "k:*")
                _sync_slot_param(w, sub_dst, val.keywords.default.values, sub_src)
        elif isinstance(val, LazyIter):
            if val.op == "genexp":
                continue
            for idx, aslot in enumerate(val.arg_slots):
                if aslot.values:
                    tag = f"a:{idx}"
                    sub_dst = _derive_data_slot(dst_slot, tag)
                    assert sub_dst is not None
                    sub_src = aslot.sync_slots | _derive_data_slots(cur_src, tag)
                    _sync_slot_param(w, sub_dst, aslot.values, sub_src)
        elif isinstance(val, Tup):
            has_slots = len(val.slots) == len(val.items)
            for idx, item in enumerate(val.items):
                item_src = cur_src | (val.slots[idx].sync_slots if has_slots else _EMPTY_SLOTS)
                for sub_v in item:
                    pending.append((sub_v, item_src))
        elif isinstance(val, SeqT):
            for sub_v in val.elems:
                pending.append((sub_v, cur_src))
        elif isinstance(val, KeyMap):
            for _k, s in val.entries:
                for sub_v in s.values:
                    pending.append((sub_v, cur_src | s.sync_slots))
            if val.default.present:
                for sub_v in val.default.values:
                    pending.append((sub_v, cur_src | val.default.sync_slots))
        elif is_dict_site(val):
            assert isinstance(val, Site)
            local_st = w.dicts.get(val)
            if local_st is not None:
                pending.append((local_st.mapping, cur_src))
        elif isinstance(val, Site):
            local_elems = w.local_seq_elems.get(val)
            if local_elems:
                seq_src = cur_src | frozenset(w.local_seq_sync.get(val, ()))
                for sub_v in local_elems:
                    pending.append((sub_v, seq_src))
        elif isinstance(val, DictView):
            for sub_v in val.sites:
                pending.append((sub_v, cur_src))


def _sync_slot_param(
    w: Walker,
    dst_slot: SyncSlot,
    values: Values,
    src_slots: FrozenSet[SyncSlot],
) -> None:
    """需求驱动的同步回调供应与交集传播：99%+ 无需求业务参数零容器/字段订阅。"""
    if not values:
        return
    quals = w.extract_sync_callables(values, subscribe=False)
    has_nested = w.has_container_or_inst(values)
    if not quals and not has_nested:
        return
    if has_nested and dst_slot[0] == "param" and any(isinstance(v, _COMPOUND_CARRIER_TYPES) for v in values):
        _sync_compound_data_slots(w, dst_slot, values, src_slots)
    if quals:
        w.solver.write_origins(("supply", dst_slot), frozenset(quals))
    demanded = w.solver.read_origins(("demand", dst_slot))
    if not demanded:
        return
    if has_nested:
        quals = w.extract_sync_callables(values, subscribe=True)
        if quals:
            w.solver.write_origins(("supply", dst_slot), frozenset(quals))
    needed = set(demanded & quals)
    if not needed:
        return
    per_qual_slots = _collect_nested_src_slots(w, values, src_slots, needed)
    supply_cache: Dict[SyncSlot, FrozenSet[str]] = {}
    local_deliver: List[str] = []
    forward_by_slot: Dict[SyncSlot, Set[str]] = {}
    for qual in sorted(needed):
        is_forwarded = False
        for s_slot in per_qual_slots[qual]:
            supplied = supply_cache.get(s_slot)
            if supplied is None:
                supplied = w.solver.read_origins(("supply", s_slot))
                supply_cache[s_slot] = supplied
            if qual in supplied:
                forward_by_slot.setdefault(s_slot, set()).add(qual)
                is_forwarded = True
        if not is_forwarded:
            local_deliver.append(qual)
    for s_slot, qset in forward_by_slot.items():
        w.solver.write_origins(("demand", s_slot), frozenset(qset))
    if local_deliver:
        w.deliver_sync_callables(local_deliver)


def pass_arguments(
    w: Walker,
    function: FunctionInfo,
    bound: BoundCall,
) -> None:
    """按统一绑定结果写所有具名形参（含 ``receiver``）、缺省默认值、``*args`` 与 ``**kwargs``。"""
    signature = function.signature
    assert signature is not None
    for name, slot in bound.slots.items():
        dst_slot: SyncSlot = ("param", function.qual, name)
        if slot.values:
            publish_escaping_values(w, slot.values, target_slot=dst_slot, src_slots=slot.sync_slots)
            w.solver.write(param_key(function.qual, name), slot.values)
        if slot.absent and name in signature.defaults:
            def_vals = w.solver.read(default_val_key(function.qual, name))
            if def_vals:
                w.solver.write(param_key(function.qual, name), def_vals)
        _sync_slot_param(w, dst_slot, slot.values, slot.sync_slots)
    if signature.vararg is not None:
        vval = vararg_value(bound)
        v_dst: SyncSlot = ("param", function.qual, signature.vararg)
        if vval:
            publish_escaping_values(w, vval, target_slot=v_dst)
            w.solver.write(param_key(function.qual, signature.vararg), vval)
        _sync_slot_param(w, v_dst, vval, _EMPTY_SLOTS)
    if signature.kwarg is not None and bound.var_kw_map != KEYMAP_BOTTOM:
        kw_vals = bound.var_kw_map.all_values()
        kw_dst: SyncSlot = ("param", function.qual, signature.kwarg)
        publish_escaping_values(w, frozenset({bound.var_kw_map}), target_slot=kw_dst)
        if kw_vals:
            publish_escaping_values(w, kw_vals, target_slot=kw_dst)
        w.solver.write(param_key(function.qual, signature.kwarg), frozenset({bound.var_kw_map}))
        _sync_slot_param(w, kw_dst, frozenset({bound.var_kw_map}), _EMPTY_SLOTS)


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
                            publish_escaping_values(w, eff_vals)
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


def _dict_fromkeys(w: Walker, node: ast.AST, pack: CallPack) -> Tuple[Values, FrozenSet[SyncSlot]]:
    bound = bind_call_pack(_DICT_FROMKEYS_SIG, pack)
    iter_slot = bound.slot("iterable")
    val_slot = bound.slot("value")
    site = new_container(w, node, "dict")
    if iter_slot.is_bottom:
        init_dict_site(w, site, KEYMAP_BOTTOM, EMPTY)
        return frozenset({site}), _EMPTY_SLOTS
    keys = w.iterate(iter_slot.values, node, iter_sync_slots=iter_slot.sync_slots)
    w.protocol(keys, HASH, node)
    if _slot_iter_len_cap(w, iter_slot) == 0:
        init_dict_site(w, site, KEYMAP_EMPTY, keys)
    else:
        val_vals = join(val_slot.values, frozenset({NONE_VAL}) if val_slot.absent else EMPTY)
        init_dict_site(w, site, keymap_from_unknown(val_vals, sync_slots=val_slot.sync_slots), keys)
    return frozenset({site}), _EMPTY_SLOTS


def _external_call_sync(w: Walker, name: str, node: ast.AST, pack: CallPack) -> Tuple[Values, FrozenSet[SyncSlot]]:
    if name == "builtins.dict.fromkeys":
        return _dict_fromkeys(w, node, pack)
    if name == "builtins.str.join":
        bound_join = bind_call_pack(_STR_JOIN_UNBOUND_SIG, pack)
        iter_slot = bound_join.slot("iterable")
        if iter_slot.present:
            w.iterate(iter_slot.values, node, iter_sync_slots=iter_slot.sync_slots)
        return EMPTY, _EMPTY_SLOTS
    api = EXTERNAL_API.get(name)
    if api is None:
        if name not in _PURE_INSPECT_BUILTINS:
            w.mark_escaped_values(_pack_all_values(pack))
        return external_instance(w.program.index.externals, name), _EMPTY_SLOTS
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
    iterated: List[Values] = []
    iterated_sync_set: Set[SyncSlot] = set()
    for param in api.iterates:
        for slot in _param_slots(bound, api.signature.vararg, param):
            it_vals, it_sync = w.iterate_sync(slot.values, node, iter_sync_slots=slot.sync_slots)
            iterated.append(it_vals)
            if it_sync:
                iterated_sync_set.update(it_sync)
    iterated_sync = frozenset(iterated_sync_set) if iterated_sync_set else _EMPTY_SLOTS
    sync_fn = _EXTERNAL_RESULTS_SYNC.get(name)
    if sync_fn is not None:
        produced, out_slots = sync_fn(w, name, bound, iterated, iterated_sync, node)
    else:
        result_fn = _EXTERNAL_RESULTS.get(name)
        produced = (
            external_instance(w.program.index.externals, name)
            if result_fn is None
            else result_fn(w, name, bound, iterated, node)
        )
        out_slots = _EMPTY_SLOTS
    ret_vals: List[Values] = []
    ret_slots: Set[SyncSlot] = set(out_slots)
    for param in api.returns:
        rslot = bound.slot(param)
        if rslot.present:
            ret_vals.append(rslot.values)
            if rslot.sync_slots:
                ret_slots.update(rslot.sync_slots)
    return (
        join(produced, *(answered if api.protocol_result else ()), *ret_vals),
        frozenset(ret_slots) if ret_slots else _EMPTY_SLOTS,
    )


def _param_slots(bound: BoundCall, vararg_name: Optional[str], param: str) -> List[Slot]:
    if param == vararg_name:
        if bound.var_pos_variants is not None and len(bound.var_pos_variants) == 1:
            return list(bound.var_pos_variants[0])
        return [item.slot for item in bound.var_pos_items if item.slot.present]
    slot = bound.slot(param)
    return [slot] if slot.present else []


def _param_value_groups(bound: BoundCall, vararg_name: Optional[str], param: str) -> List[Values]:
    return [slot.values for slot in _param_slots(bound, vararg_name, param)]


def new_container(w: Walker, node: ast.AST, kind: str) -> Site:
    assert isinstance(node, LOCATED)
    return Site(w.rel, node.lineno, node.col_offset, kind)


def _dict_site_len_cap(w: Walker, site: Site) -> int:
    km = dict_read_map(w, site)
    if km == KEYMAP_BOTTOM:
        return 2
    if km == KEYMAP_EMPTY:
        return 0
    if km.default.present:
        return 2
    present_count = sum(1 for _k, s in km.entries if s.present)
    return min(2, present_count)


def site_len_cap(w: Walker, site: Site) -> int:
    """容器 ``Site`` 的元素数三档上界：0=确定为空、1=最多一个、2=多个或未知。"""
    if is_dict_site(site):
        return _dict_site_len_cap(w, site)
    marks = w.solver.read_origins(("seq_len", site))
    local_marks = w.local_seq_len_marks.get(site)
    if local_marks:
        marks = marks | local_marks
    return 2 if "*" in marks else min(2, len(marks))


def _single_iter_len_cap(w: Walker, val: Value) -> int:
    if isinstance(val, Tup):
        return min(2, len(val.items))
    if isinstance(val, DictView):
        if not val.sites:
            return 0
        return max(_dict_site_len_cap(w, s) for s in val.sites)
    if isinstance(val, Site):
        return site_len_cap(w, val)
    if isinstance(val, LazyIter):
        if val.op == "zip_empty":
            return 0
        if val.op == "genexp":
            if not val.arg_slots:
                return 2
            first_cap = _slot_iter_len_cap(w, val.arg_slots[0])
            if first_cap == 0:
                return 0
            local_node = w.local_gen_nodes.get(val.gen_key) if val.gen_key is not None else None
            if local_node is not None and len(local_node.generators) == 1:
                return first_cap
            return 2
        if val.op in ("zip", "map"):
            return min((_slot_iter_len_cap(w, s) for s in val.arg_slots), default=0)
        if val.op in ("filter", "enumerate") and val.arg_slots:
            return _slot_iter_len_cap(w, val.arg_slots[0])
        return 2
    return 2


def iter_len_cap(w: Walker, values: Values) -> int:
    """可迭代值集的三档元素数上界；类型未知时保守返回 2。"""
    real = [v for v in values if not isinstance(v, NoneVal)]
    if not real:
        return 2
    return max(_single_iter_len_cap(w, v) for v in real)


def _slot_iter_len_cap(w: Walker, slot: Slot) -> int:
    if slot.is_bottom:
        return 2
    return iter_len_cap(w, slot.values)


def _collected_sync(
    w: Walker,
    name: str,
    bound: BoundCall,
    iterated: List[Values],
    iterated_sync: FrozenSet[SyncSlot],
    node: ast.AST,
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    if name == "builtins.sorted":
        iter_slot = bound.slot("iterable")
        _order(w, bound, join(*iterated), ast.Lt, node, len_cap=_slot_iter_len_cap(w, iter_slot))
    if name in _HASHED_COLLECTIONS:
        w.protocol(join(*iterated), HASH, node)
    if name in _EMPTY_CONSTRUCTED:
        iter_slot = bound.slot("iterable")
        site = new_container(w, node, _EMPTY_CONSTRUCTED[name])
        w.local_created_seq_sites.add(site)
        if iter_slot.present:
            add_elements(
                w,
                site,
                join(*iterated),
                node,
                count=_slot_iter_len_cap(w, iter_slot),
                sync_slots=iterated_sync,
            )
        return frozenset({site}), _EMPTY_SLOTS
    if iterated:
        return frozenset({SeqT(join(*iterated))}), iterated_sync
    return external_instance(w.program.index.externals, name), _EMPTY_SLOTS


def _dict(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    """``dict(*args, **kw)``：完整保留 ``iterable`` 省略与传参双分支并写入局部 ``w.dicts``。"""
    site = new_container(w, node, "dict")
    all_keys: List[Values] = []
    iter_slot = bound.slot("iterable")
    base_map = KEYMAP_BOTTOM
    if not iter_slot.is_bottom:
        if iter_slot.present:
            base_map = keymap_join(
                base_map,
                _overlay_spread_into(
                    w, KEYMAP_EMPTY, iter_slot.values, node, all_keys, iter_sync_slots=iter_slot.sync_slots
                ),
            )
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
        for item in bound.var_pos_items:
            if not item.slot.present:
                continue
            for source in item.slot.values:
                if isinstance(source, NoneVal):
                    continue
                keys, vals = mapping_items(w, source, node, iter_sync_slots=item.slot.sync_slots)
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


def create_iter_slot(w: Walker, raw_slot: Slot, node: ast.AST) -> Slot:
    """迭代器创建期原语：对输入序列立即取迭代器（触发 ``__iter__``、不提前调 ``__getitem__``），保留空态与来源。"""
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
        sync_slots=raw_slot.sync_slots,
    )


def _enumerated(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    iter_slot = bound.slot("iterable")
    if iter_slot.is_bottom:
        return EMPTY
    return frozenset({LazyIter("enumerate", SLOT_BOTTOM, (create_iter_slot(w, iter_slot, node),))})


def _zipped(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    if bound.var_pos_variants is not None:
        if not bound.var_pos_variants:
            return EMPTY
        found: List[Value] = []
        for row in bound.var_pos_variants:
            if row:
                created = tuple(create_iter_slot(w, s, node) for s in row)
                found.append(LazyIter("zip", SLOT_BOTTOM, created))
            else:
                found.append(LazyIter("zip_empty", SLOT_BOTTOM, ()))
        return normalize(frozenset(found)) if found else EMPTY
    slots = tuple(create_iter_slot(w, item.slot, node) for item in bound.var_pos_items if item.slot.present)
    return frozenset({LazyIter("zip_var", SLOT_BOTTOM, slots)}) if slots else EMPTY


def _reduce_sync(
    w: Walker,
    name: str,
    bound: BoundCall,
    iterated: List[Values],
    iterated_sync: FrozenSet[SyncSlot],
    node: ast.AST,
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    fn_slot = bound.slot("function")
    seq_slot = bound.slot("sequence")
    init_slot = bound.slot("initial")
    if fn_slot.is_bottom or seq_slot.is_bottom or init_slot.is_bottom:
        return EMPTY, _EMPTY_SLOTS
    funcs = fn_slot.values
    iter_slot = create_iter_slot(w, seq_slot, node)
    elem_slot = advance_iter_slot(w, iter_slot, node, iter_sync_slots=_EMPTY_SLOTS)
    if elem_slot.is_bottom:
        return EMPTY, _EMPTY_SLOTS
    if not elem_slot.present:
        return (init_slot.values, init_slot.sync_slots) if init_slot.present else (EMPTY, _EMPTY_SLOTS)
    if init_slot.absent and not init_slot.present and _slot_iter_len_cap(w, iter_slot) <= 1:
        return elem_slot.values, elem_slot.sync_slots
    fn_sync_slots = fn_slot.sync_slots
    acc_slot = SLOT_BOTTOM
    if init_slot.present:
        acc_slot = slot_join(acc_slot, init_slot)
    if init_slot.absent:
        acc_slot = slot_join(acc_slot, elem_slot)
    acc = acc_slot.values
    while True:
        step = invoke(
            w,
            funcs,
            node,
            CallPack((PosItem(slot_present(acc, sync_slots=acc_slot.sync_slots)), PosItem(elem_slot)), KEYMAP_EMPTY),
            sync_slots=fn_sync_slots,
        )
        merged = join(acc, step)
        if merged == acc:
            return merged, acc_slot.sync_slots
        acc = merged


def _iter_sync(
    w: Walker,
    name: str,
    bound: BoundCall,
    iterated: List[Values],
    iterated_sync: FrozenSet[SyncSlot],
    node: ast.AST,
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    sentinel = bound.slot("sentinel")
    obj_slot = bound.slot("object")
    found: List[Values] = []
    out_slots: FrozenSet[SyncSlot] = _EMPTY_SLOTS
    if sentinel.absent:
        found.append(w.iterator(obj_slot.values, node))
        out_slots = obj_slot.sync_slots
    if sentinel.present:
        found.append(frozenset({LazyIter("iter_sentinel", obj_slot, ())}))
    return join(*found), out_slots


def _map(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    fn_slot = bound.slot("func")
    if bound.var_pos_variants is not None:
        if not bound.var_pos_variants:
            return EMPTY
        found: List[Value] = []
        for row in bound.var_pos_variants:
            if row:
                created = tuple(create_iter_slot(w, s, node) for s in row)
                found.append(LazyIter("map", fn_slot, created))
        return normalize(frozenset(found)) if found else EMPTY
    slots = tuple(create_iter_slot(w, item.slot, node) for item in bound.var_pos_items if item.slot.present)
    return frozenset({LazyIter("map", fn_slot, slots)}) if slots else EMPTY


def _filter(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    fn_slot = bound.slot("function")
    iter_slot = bound.slot("iterable")
    if fn_slot.is_bottom or iter_slot.is_bottom:
        return EMPTY
    return frozenset({LazyIter("filter", fn_slot, (create_iter_slot(w, iter_slot, node),))})


def advance_iter_values_sync(
    w: Walker,
    iterators: Values,
    node: ast.AST,
    *,
    iter_sync_slots: FrozenSet[SyncSlot],
) -> Slot:
    """以 ``advance_iter_slot`` 为共同底座推进一组迭代器值并一次交出元素值与来源槽。"""
    return advance_iter_slot(w, slot_present(iterators, sync_slots=iter_sync_slots), node, iter_sync_slots=_EMPTY_SLOTS)


def advance_iter_slot(
    w: Walker,
    iter_slot: Slot,
    node: ast.AST,
    *,
    iter_sync_slots: FrozenSet[SyncSlot],
) -> Slot:
    """推进已创建迭代器槽：区分确定空容器（不触发回调）与非空，统一保留元素真实来源并实时读取动态字典视图。"""
    if iter_slot.is_bottom:
        return SLOT_BOTTOM
    slot_sync = iter_sync_slots | iter_slot.sync_slots
    real = [v for v in iter_slot.values if not isinstance(v, NoneVal)]
    if not real:
        return slot_present(EMPTY, sync_slots=slot_sync) if (iter_slot.non_none or iter_slot.present) else SLOT_ABSENT
    acc = SLOT_BOTTOM
    for val in real:
        if isinstance(val, Tup):
            if val.items:
                vals = join(*val.items)
                tup_sync: Set[SyncSlot] = set(slot_sync)
                if len(val.slots) == len(val.items):
                    for s in val.slots:
                        if s.sync_slots:
                            tup_sync.update(s.sync_slots)
                acc = slot_join(acc, slot_present(vals, sync_slots=_filter_sync(w, vals, frozenset(tup_sync))))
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
                    k_vals = dict_read_keys(w, site)
                    acc = slot_join(acc, slot_present(k_vals, sync_slots=_filter_sync(w, k_vals, slot_sync)))
                elif val.kind == "values":
                    v_vals = km.all_values()
                    val_sync = _filter_sync(w, v_vals, slot_sync | _keymap_value_sync(km))
                    acc = slot_join(acc, slot_present(v_vals, sync_slots=val_sync))
                else:
                    k_vals = dict_read_keys(w, site)
                    v_vals = km.all_values()
                    k_sync = _filter_sync(w, k_vals, slot_sync)
                    v_sync = _filter_sync(w, v_vals, slot_sync | _keymap_value_sync(km))
                    if k_sync or v_sync:
                        k_slot = slot_present(k_vals, sync_slots=k_sync)
                        v_slot = slot_present(v_vals, sync_slots=v_sync)
                        tup_val: Value = Tup((k_vals, v_vals), (k_slot, v_slot))
                    else:
                        tup_val = Tup((k_vals, v_vals))
                    acc = slot_join(
                        acc,
                        slot_present(frozenset({tup_val}), sync_slots=_filter_sync(w, frozenset({tup_val}), slot_sync)),
                    )
        elif is_dict_site(val):
            assert isinstance(val, Site)
            km = dict_read_map(w, val)
            if km == KEYMAP_BOTTOM:
                acc = slot_join(acc, SLOT_BOTTOM)
            elif km == KEYMAP_EMPTY:
                acc = slot_join(acc, SLOT_ABSENT)
            else:
                k_vals = dict_read_keys(w, val)
                acc = slot_join(acc, slot_present(k_vals, sync_slots=_filter_sync(w, k_vals, slot_sync)))
        elif isinstance(val, Site):
            if site_len_cap(w, val) > 0:
                elems = w.solver.read(("elems", val))
                seq_sync = _filter_sync(w, elems, slot_sync | frozenset(w.local_seq_sync.get(val, ())))
                acc = slot_join(acc, slot_present(elems, sync_slots=seq_sync))
            else:
                acc = slot_join(acc, SLOT_ABSENT)
        elif isinstance(val, SeqT):
            acc = slot_join(acc, slot_present(val.elems, sync_slots=_filter_sync(w, val.elems, slot_sync)))
        elif isinstance(val, MapT):
            acc = slot_join(acc, slot_present(val.keys, sync_slots=_filter_sync(w, val.keys, slot_sync)))
        elif isinstance(val, LazyIter):
            nested = consume_lazy_iter_slot(w, val, node, iter_sync_slots=slot_sync)
            acc = slot_join(acc, nested)
        else:
            next_vals = w.protocol(frozenset({val}), ("__next__",), node)
            acc = slot_join(acc, slot_present(next_vals, sync_slots=_filter_sync(w, next_vals, slot_sync)))
    return acc


def consume_lazy_iter_slot(
    w: Walker,
    lazy: LazyIter,
    node: ast.AST,
    *,
    iter_sync_slots: FrozenSet[SyncSlot],
) -> Slot:
    if lazy.op == "genexp":
        gen_key = lazy.gen_key
        if gen_key is None or not lazy.arg_slots:
            return SLOT_ABSENT
        local_node = w.local_gen_nodes.get(gen_key)
        if local_node is not None:
            return w.eval_genexp_body(local_node, lazy.arg_slots[0], iter_sync_slots)
        if iter_sync_slots:
            for s in iter_sync_slots:
                w.solver.write_origins(("gen_demand", s, gen_key), frozenset({"1"}))
        else:
            w.solver.write_origins(("gen_demand", ("escape", gen_key), gen_key), frozenset({"1"}))
        state = w.solver.read_origins(("gen_state", gen_key))
        if not state:
            return SLOT_BOTTOM
        vals = w.solver.read(("gen_elems", gen_key))
        return Slot(
            present="present" in state,
            absent="absent" in state,
            values=vals,
            has_synthetic=True,
            non_none=bool(vals - {NONE_VAL}),
            sync_slots=frozenset({_gen_sync_slot(gen_key)}),
        )
    if lazy.op == "seqiter":
        return slot_present(
            w.protocol(lazy.arg_slots[0].values, ("__getitem__",), node),
            sync_slots=lazy.arg_slots[0].sync_slots | _derive_data_slots(iter_sync_slots, "a:0"),
        )
    if lazy.op == "iter_sentinel":
        cb_sync = lazy.func_slot.sync_slots | iter_sync_slots
        res = invoke(w, lazy.func_slot.values, node, library_pack(()), sync_slots=cb_sync)
        return slot_present(res)
    if lazy.op == "filter":
        arg0_sync = _derive_data_slots(iter_sync_slots, "a:0")
        elem_slot = advance_iter_slot(w, lazy.arg_slots[0], node, iter_sync_slots=arg0_sync)
        if not elem_slot.present:
            return SLOT_BOTTOM if elem_slot.is_bottom else SLOT_ABSENT
        fn_vals = lazy.func_slot.values
        callables = fn_vals - {NONE_VAL}
        if callables:
            cb_sync = lazy.func_slot.sync_slots | iter_sync_slots
            pred_res = invoke(
                w,
                callables,
                node,
                CallPack((PosItem(elem_slot),), KEYMAP_EMPTY),
                sync_slots=cb_sync,
            )
            w.protocol(pred_res, TRUTH, node)
        if NONE_VAL in fn_vals:
            w.protocol(elem_slot.values, TRUTH, node)
        return elem_slot
    if lazy.op == "map":
        col_slots: List[Slot] = []
        for idx, col_slot in enumerate(lazy.arg_slots):
            col_sync = _derive_data_slots(iter_sync_slots, f"a:{idx}")
            consumed = advance_iter_slot(w, col_slot, node, iter_sync_slots=col_sync)
            if consumed.is_bottom:
                return SLOT_BOTTOM
            if not consumed.present:
                return SLOT_ABSENT
            col_slots.append(consumed)
        cb_sync = lazy.func_slot.sync_slots | iter_sync_slots
        res = invoke(
            w,
            lazy.func_slot.values,
            node,
            CallPack(tuple(PosItem(s) for s in col_slots), KEYMAP_EMPTY),
            sync_slots=cb_sync,
        )
        return slot_present(res)
    if lazy.op == "enumerate":
        arg0_sync = _derive_data_slots(iter_sync_slots, "a:0")
        elem_slot = advance_iter_slot(w, lazy.arg_slots[0], node, iter_sync_slots=arg0_sync)
        if not elem_slot.present:
            return SLOT_BOTTOM if elem_slot.is_bottom else SLOT_ABSENT
        if elem_slot.sync_slots and values_need_sync(w, elem_slot.values):
            idx_slot = slot_present(EMPTY)
            return slot_present(frozenset({Tup((EMPTY, elem_slot.values), (idx_slot, elem_slot))}))
        return slot_present(frozenset({Tup((EMPTY, elem_slot.values))}))
    if lazy.op == "zip":
        col_slots = []
        has_any_sync = False
        for idx, col_slot in enumerate(lazy.arg_slots):
            col_sync = _derive_data_slots(iter_sync_slots, f"a:{idx}")
            consumed = advance_iter_slot(w, col_slot, node, iter_sync_slots=col_sync)
            if consumed.is_bottom:
                return SLOT_BOTTOM
            if not consumed.present:
                return SLOT_ABSENT
            if consumed.sync_slots:
                has_any_sync = True
            col_slots.append(consumed)
        if has_any_sync:
            return slot_present(frozenset({Tup(tuple(s.values for s in col_slots), tuple(col_slots))}))
        return slot_present(frozenset({Tup(tuple(s.values for s in col_slots))}))
    if lazy.op == "zip_var":
        col_vals: List[Values] = []
        col_syncs: Set[SyncSlot] = set()
        for idx, col_slot in enumerate(lazy.arg_slots):
            col_sync = _derive_data_slots(iter_sync_slots, f"a:{idx}")
            consumed = advance_iter_slot(w, col_slot, node, iter_sync_slots=col_sync)
            if consumed.is_bottom:
                return SLOT_BOTTOM
            if not consumed.present:
                return SLOT_ABSENT
            col_vals.append(consumed.values)
            if consumed.sync_slots:
                col_syncs.update(consumed.sync_slots)
        return (
            slot_present(frozenset({SeqT(join(*col_vals))}), sync_slots=frozenset(col_syncs))
            if col_vals
            else SLOT_ABSENT
        )
    return SLOT_ABSENT


def _reversed_sync(
    w: Walker,
    name: str,
    bound: BoundCall,
    iterated: List[Values],
    iterated_sync: FrozenSet[SyncSlot],
    node: ast.AST,
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    seq_slot = bound.slot("sequence")
    return w.iterator(seq_slot.values, node, BACKWARD), seq_slot.sync_slots


def _next_sync(
    w: Walker,
    name: str,
    bound: BoundCall,
    iterated: List[Values],
    iterated_sync: FrozenSet[SyncSlot],
    node: ast.AST,
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    iter_slot = bound.slot("iterator")
    elem_slot = advance_iter_slot(w, iter_slot, node, iter_sync_slots=_EMPTY_SLOTS)
    return elem_slot.values, elem_slot.sync_slots


def _pick_sync(
    operator: type,
    w: Walker,
    name: str,
    bound: BoundCall,
    iterated: List[Values],
    iterated_sync: FrozenSet[SyncSlot],
    node: ast.AST,
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    slots = _param_slots(bound, "args", "args")
    joined = join(*(s.values for s in slots))
    arg_sync = frozenset().union(*(s.sync_slots for s in slots))
    found: List[Values] = []
    out_sync: Set[SyncSlot] = set()
    len_cap = 0
    if bound.var_pos_variants is not None:
        if any(len(row) == 1 for row in bound.var_pos_variants):
            it_vals, it_sync = w.iterate_sync(joined, node, iter_sync_slots=arg_sync)
            found.append(it_vals)
            out_sync.update(it_sync)
            len_cap = max(len_cap, iter_len_cap(w, joined))
        if any(len(row) >= 2 for row in bound.var_pos_variants):
            found.append(joined)
            out_sync.update(arg_sync)
            len_cap = 2
    else:
        plain = sum(1 for item in bound.var_pos_items if not item.starred)
        spread = plain < len(bound.var_pos_items)
        if plain == 1 or (plain == 0 and spread):
            it_vals, it_sync = w.iterate_sync(joined, node, iter_sync_slots=arg_sync)
            found.append(it_vals)
            out_sync.update(it_sync)
            len_cap = max(len_cap, iter_len_cap(w, joined))
        if plain >= 2 or spread:
            found.append(joined)
            out_sync.update(arg_sync)
            len_cap = 2
    candidates = join(*found)
    _order(w, bound, candidates, operator, node, len_cap=len_cap)
    return candidates, (frozenset(out_sync) if out_sync else _EMPTY_SLOTS)


def _order(
    w: Walker,
    bound: BoundCall,
    items: Values,
    operator: type,
    node: ast.AST,
    *,
    len_cap: int,
) -> None:
    """``sorted`` / ``list.sort`` / ``min`` / ``max``：确定为空时短路 ``key`` 与比较，单元素保留 ``key`` 调用。"""
    if len_cap == 0:
        return
    key_slot = bound.slot("key")
    callables = key_slot.values - {NONE_VAL}
    if callables:
        key_results = invoke(w, callables, node, library_pack((items,)), sync_slots=key_slot.sync_slots)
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


def _getattr_sync(
    w: Walker,
    name: str,
    bound: BoundCall,
    iterated: List[Values],
    iterated_sync: FrozenSet[SyncSlot],
    node: ast.AST,
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    obj_slot = bound.slot("object")
    attr_names = sorted(bound.slot("name").const_strs())
    found: List[Values] = []
    out_slots: Set[SyncSlot] = set()
    for attr in attr_names:
        vals, sl = w.attribute_load_sync(obj_slot.values, obj_slot.sync_slots, attr, node, callee=False)
        found.append(vals)
        if sl:
            out_slots.update(sl)
    return join(*found), (frozenset(out_slots) if out_slots else _EMPTY_SLOTS)


def _setattr(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    val_slot = bound.slot("value")
    if val_slot.present:
        receivers = bound.values("object")
        name_slot = bound.slot("name")
        const_names = sorted(name_slot.const_strs())
        all_const = (
            not name_slot.has_synthetic
            and bool(name_slot.sources)
            and all(isinstance(src.expr, ast.Constant) and isinstance(src.expr.value, str) for src in name_slot.sources)
        )
        for attr in const_names:
            w.attribute_store(receivers, attr, val_slot.values, node, value_sync_slots=val_slot.sync_slots)
        if not all_const:
            w.dynamic_attribute_store(receivers, val_slot.values, node, value_sync_slots=val_slot.sync_slots)
    return EMPTY


def _cast(w: Walker, name: str, bound: BoundCall, iterated: List[Values], node: ast.AST) -> Values:
    """延迟解析 ``typing.cast(typ, val)``：仅在绑定到 ``typ`` 槽时按真实来源作用域求类型。"""
    typ_slot = bound.slot("typ")
    found: List[Values] = [runtime_type_values(w.program, typ_slot.values)]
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
    fn_slot = bound.slot("func")
    funcs = fn_slot.values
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
                    func_sync_slots=callee.func_sync_slots | fn_slot.sync_slots,
                )
            )
        else:
            found.append(
                PartialV(
                    func=callee,
                    args=cap_partial_args(new_pos),
                    keywords=layer_kw,
                    exact_kw=layer_exact,
                    func_sync_slots=fn_slot.sync_slots,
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
ExternalSyncResult = Callable[
    ["Walker", str, BoundCall, List[Values], FrozenSet[SyncSlot], ast.AST], Tuple[Values, FrozenSet[SyncSlot]]
]
_EXTERNAL_RESULTS_SYNC: Dict[str, ExternalSyncResult] = {
    "builtins.list": _collected_sync,
    "builtins.tuple": _collected_sync,
    "builtins.set": _collected_sync,
    "builtins.frozenset": _collected_sync,
    "builtins.sorted": _collected_sync,
    "builtins.iter": _iter_sync,
    "builtins.reversed": _reversed_sync,
    "builtins.next": _next_sync,
    "builtins.min": functools.partial(_pick_sync, ast.Lt),
    "builtins.max": functools.partial(_pick_sync, ast.Gt),
    "builtins.getattr": _getattr_sync,
    "functools.reduce": _reduce_sync,
}
_EXTERNAL_RESULTS: Dict[str, ExternalResult] = {
    "builtins.dict": _dict,
    "collections.defaultdict": _defaultdict,
    "builtins.sum": _summed,
    "builtins.any": _tested,
    "builtins.all": _tested,
    "builtins.enumerate": _enumerated,
    "builtins.zip": _zipped,
    "builtins.map": _map,
    "builtins.filter": _filter,
    "builtins.type": _type,
    "builtins.setattr": _setattr,
    "typing.cast": _cast,
    "dataclasses.replace": _replace,
    "functools.partial": _partial,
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


def container_methods_sync(
    w: Walker,
    receivers: Values,
    name: str,
    node: ast.AST,
    pack: CallPack,
    *,
    allow_strong: bool,
    recv_sync_slots: FrozenSet[SyncSlot],
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    """整组容器接收者基于同一前态批处理：``d.copy()`` 汇合后单次写入，字典方法全走 ``Signature`` 绑定。"""
    dict_sites: List[Site] = [v for v in receivers if is_dict_site(v)]  # type: ignore[misc]
    other_containers = [v for v in receivers if not is_dict_site(v)]
    found: List[Values] = []
    out_slots: Set[SyncSlot] = set()
    if dict_sites:
        d_vals, d_slots = _dict_sites_method_sync(
            w, receivers, dict_sites, name, node, pack, allow_strong=allow_strong, recv_sync_slots=recv_sync_slots
        )
        found.append(d_vals)
        if d_slots:
            out_slots.update(d_slots)
    pos_items = pack.pos
    for value in other_containers:
        if isinstance(value, Site) and value.kind == "set" and name in _SET_KEY_REMOVALS and pos_items:
            hash_keys(w, (value,), pos_items[0].slot.values, node)
        if name == "sort" and (isinstance(value, SeqT) or (isinstance(value, Site) and value.kind == "list")):
            _order(
                w,
                bind_call_pack(LIST_SORT.signature, pack),
                w.elements(value),
                ast.Lt,
                node,
                len_cap=site_len_cap(w, value) if isinstance(value, Site) else 2,
            )
        if isinstance(value, Site):
            found.append(_seq_site_method(w, value, name, pos_items, node))
            if name in ("pop", "copy"):
                out_slots.update(recv_sync_slots)
                local_ss = w.local_seq_sync.get(value)
                if local_ss:
                    out_slots.update(local_ss)
        elif isinstance(value, MapT):
            found.append(_mapt_method(w, value, name, node, pack))
            if name in ("get", "pop", "setdefault", "values", "items", "copy", "popitem") and recv_sync_slots:
                out_slots.update(recv_sync_slots)
        elif isinstance(value, SeqT):
            found.append(value.elems if name == "pop" else frozenset({value}) if name == "copy" else EMPTY)
            if name in ("pop", "copy") and recv_sync_slots:
                out_slots.update(recv_sync_slots)
    return join(*found), (frozenset(out_slots) if out_slots else _EMPTY_SLOTS)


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


def _seq_site_method(w: Walker, value: Site, name: str, pos_items: Tuple[PosItem, ...], node: ast.AST) -> Values:
    elems = ("elems", value)
    if name in _LIST_ADD and pos_items:
        target_slot = pos_items[-1].slot
        add_elements(w, value, target_slot.values, node, count=1, sync_slots=target_slot.sync_slots)
    elif name == "extend" and pos_items:
        src_slot = pos_items[0].slot
        elem_vals, elem_sync = w.iterate_sync(src_slot.values, node, iter_sync_slots=src_slot.sync_slots)
        add_elements(
            w,
            value,
            elem_vals,
            node,
            count=_slot_iter_len_cap(w, src_slot),
            sync_slots=elem_sync,
        )
    elif value.kind == "set" and name == "update" and pos_items:
        all_vals: List[Values] = []
        all_sync: Set[SyncSlot] = set()
        total_cap = 0
        for other in pos_items:
            if other.starred:
                if other.tuple_variants is None:
                    ev, es = w.iterate_sync(other.slot.values, node, iter_sync_slots=other.slot.sync_slots)
                    all_vals.append(ev)
                    all_sync.update(es)
                    total_cap = 2
                else:
                    for row in other.tuple_variants:
                        row_cap = 0
                        for arg_slot in row:
                            ev, es = w.iterate_sync(arg_slot.values, node, iter_sync_slots=arg_slot.sync_slots)
                            all_vals.append(ev)
                            all_sync.update(es)
                            row_cap = min(2, row_cap + _slot_iter_len_cap(w, arg_slot))
                        total_cap = min(2, max(total_cap, row_cap))
            else:
                ev, es = w.iterate_sync(other.slot.values, node, iter_sync_slots=other.slot.sync_slots)
                all_vals.append(ev)
                all_sync.update(es)
                total_cap = min(2, total_cap + _slot_iter_len_cap(w, other.slot))
        add_elements(
            w,
            value,
            join(*all_vals),
            node,
            count=total_cap,
            sync_slots=frozenset(all_sync) if all_sync else _EMPTY_SLOTS,
        )
    elif value.kind == "set" and name == "symmetric_difference_update" and pos_items:
        src_slot = pos_items[0].slot
        elem_vals, elem_sync = w.iterate_sync(src_slot.values, node, iter_sync_slots=src_slot.sync_slots)
        add_elements(
            w,
            value,
            elem_vals,
            node,
            count=_slot_iter_len_cap(w, src_slot),
            sync_slots=elem_sync,
        )
    elif value.kind == "set" and name in _SET_FILTER_UPDATES and pos_items:
        for other in pos_items:
            w.protocol(w.iterate(other.slot.values, node, iter_sync_slots=other.slot.sync_slots), HASH, node)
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
    all_sync = frozenset().union(*(s.sync_slots for _k, s in km.entries), km.default.sync_slots)
    return Slot(present=bool(vals), absent=True, values=vals, has_synthetic=True, sync_slots=all_sync)


def _dict_sites_method_sync(
    w: Walker,
    all_receivers: Values,
    dict_sites: Sequence[Site],
    name: str,
    node: ast.AST,
    pack: CallPack,
    *,
    allow_strong: bool,
    recv_sync_slots: FrozenSet[SyncSlot],
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    if name == "copy":
        merged_map = KEYMAP_BOTTOM
        merged_keys = EMPTY
        for site in dict_sites:
            merged_map = keymap_join(merged_map, dict_read_map(w, site))
            merged_keys = join(merged_keys, dict_read_keys(w, site))
        merged_map = _attach_keymap_sync(w, merged_map, recv_sync_slots)
        copied = new_container(w, node, "dict")
        init_dict_site(w, copied, merged_map, merged_keys)
        out_sync = recv_sync_slots if values_need_sync(w, merged_map.all_values()) else _EMPTY_SLOTS
        return frozenset({copied}), out_sync
    if name == "get":
        bound = bind_call_pack(DICT_GET.signature, pack)
        key_slot, dflt_slot = bound.slot("key"), bound.slot("default")
        if key_slot.is_bottom:
            return EMPTY, _EMPTY_SLOTS
        hash_keys(w, dict_sites, key_slot.values, node)
        ckey = _slot_const_key(key_slot)
        dflt_vals = join(dflt_slot.values, frozenset({NONE_VAL}) if dflt_slot.absent else EMPTY)
        results: List[Values] = []
        res_slots: Set[SyncSlot] = set(recv_sync_slots)
        for site in dict_sites:
            slot = _lookup_slot(dict_read_map(w, site), ckey)
            if slot.is_bottom:
                continue
            if slot.sync_slots:
                res_slots.update(slot.sync_slots)
            if slot.absent:
                results.append(join(slot.values, dflt_vals))
                if dflt_slot.sync_slots:
                    res_slots.update(dflt_slot.sync_slots)
            else:
                results.append(slot.values)
        return join(*results), (frozenset(res_slots) if res_slots else _EMPTY_SLOTS)
    if name == "pop":
        bound = bind_call_pack(DICT_POP.signature, pack)
        key_slot, dflt_slot = bound.slot("key"), bound.slot("default")
        if key_slot.is_bottom:
            return EMPTY, _EMPTY_SLOTS
        hash_keys(w, dict_sites, key_slot.values, node)
        ckey = _slot_const_key(key_slot)
        results = []
        res_slots = set(recv_sync_slots)
        for site in dict_sites:
            slot = _lookup_slot(dict_read_map(w, site), ckey)
            dict_delete_key(w, site, ckey, strong=(allow_strong and can_strong_update(w, all_receivers, site)))
            if slot.is_bottom:
                continue
            if slot.sync_slots:
                res_slots.update(slot.sync_slots)
            if dflt_slot.present and slot.absent:
                results.append(join(slot.values, dflt_slot.values))
                if dflt_slot.sync_slots:
                    res_slots.update(dflt_slot.sync_slots)
            else:
                results.append(slot.values)
        return join(*results), (frozenset(res_slots) if res_slots else _EMPTY_SLOTS)
    if name == "popitem":
        results = []
        pop_slots: Set[SyncSlot] = set()
        for site in dict_sites:
            km = dict_read_map(w, site)
            k_vals = dict_read_keys(w, site)
            v_vals = km.all_values()
            k_sync = _filter_sync(w, k_vals, recv_sync_slots)
            v_sync = _filter_sync(w, v_vals, recv_sync_slots | _keymap_value_sync(km))
            if k_sync or v_sync:
                results.append(
                    frozenset(
                        {
                            Tup(
                                (k_vals, v_vals),
                                (slot_present(k_vals, sync_slots=k_sync), slot_present(v_vals, sync_slots=v_sync)),
                            )
                        }
                    )
                )
                pop_slots.update(k_sync)
                pop_slots.update(v_sync)
            else:
                results.append(frozenset({Tup((k_vals, v_vals))}))
            dict_delete_key(w, site, None, strong=(allow_strong and can_strong_update(w, all_receivers, site)))
        return join(*results), (frozenset(pop_slots) if pop_slots else _EMPTY_SLOTS)
    if name == "clear":
        for site in dict_sites:
            _dict_clear(w, site, strong=(allow_strong and can_strong_update(w, all_receivers, site)))
        return EMPTY, _EMPTY_SLOTS
    if name == "setdefault":
        return _dict_sites_setdefault_sync(
            w, all_receivers, dict_sites, node, pack, allow_strong=allow_strong, recv_sync_slots=recv_sync_slots
        )
    if name == "update":
        _dict_sites_update(w, all_receivers, dict_sites, node, pack, allow_strong=allow_strong)
        return EMPTY, _EMPTY_SLOTS
    if name in ("keys", "values", "items"):
        return frozenset({DictView(name, frozenset(dict_sites))}), recv_sync_slots
    return EMPTY, _EMPTY_SLOTS


def _dict_sites_setdefault_sync(
    w: Walker,
    all_receivers: Values,
    dict_sites: Sequence[Site],
    node: ast.AST,
    pack: CallPack,
    *,
    allow_strong: bool,
    recv_sync_slots: FrozenSet[SyncSlot],
) -> Tuple[Values, FrozenSet[SyncSlot]]:
    bound = bind_call_pack(DICT_SETDEFAULT.signature, pack)
    key_slot, dflt_slot = bound.slot("key"), bound.slot("default")
    if key_slot.is_bottom or dflt_slot.is_bottom:
        return EMPTY, _EMPTY_SLOTS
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
                sync_slots=dflt_slot.sync_slots,
            ),
            slot_present(frozenset({NONE_VAL})),
        )
    else:
        dflt_eff = dflt_slot
    results: List[Values] = []
    res_slots: Set[SyncSlot] = set(recv_sync_slots)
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
                mutated = keymap_overlay(
                    before.mapping, keymap_from_unknown(dflt_eff.values, sync_slots=dflt_eff.sync_slots)
                )
            _update_local_dict(w, site, mutated, join(before.keys, key_slot.values), strong=strong)
        elif slot.absent:
            publish_escaping_values(w, res_slot.values)
            if ckey is not None:
                mut = make_keymap({ckey: res_slot}, SLOT_BOTTOM)
            else:
                mut = make_keymap(
                    {},
                    Slot(
                        present=True,
                        absent=False,
                        values=dflt_eff.values,
                        has_synthetic=True,
                        sync_slots=dflt_eff.sync_slots,
                    ),
                )
            w.solver.write(("dict_mut_ext", site), frozenset({mut}))
            w.solver.write(("dict_keys_ext", site), key_slot.values)
        results.append(res_slot.values)
        if res_slot.sync_slots:
            res_slots.update(res_slot.sync_slots)
    return join(*results), (frozenset(res_slots) if res_slots else _EMPTY_SLOTS)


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
            keys, _vals = mapping_items(w, source, node, iter_sync_slots=m_slot.sync_slots)
            w.protocol(keys, HASH, node)
            if keys:
                pos_keys_list.append(keys)
        pos_unpacked: KeyMap = unpack_mapping(w, m_slot.values, node, iter_sync_slots=m_slot.sync_slots)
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
                publish_escaping_values(w, pos_unpacked.all_values())
                ext_pos = _ext_mut_keymap(pos_unpacked)
                if ext_pos != KEYMAP_BOTTOM:
                    w.solver.write(("dict_mut_ext", site), frozenset({ext_pos}))
            if kw_map != KEYMAP_EMPTY and kw_map != KEYMAP_BOTTOM:
                publish_escaping_values(w, kw_map.all_values())
                ext_kw = _ext_mut_keymap(kw_map)
                if ext_kw != KEYMAP_BOTTOM:
                    w.solver.write(("dict_mut_ext", site), frozenset({ext_kw}))


def add_elements(
    w: Walker,
    site: Site,
    values: Values,
    node: ast.AST,
    *,
    count: int,
    sync_slots: FrozenSet[SyncSlot] = _EMPTY_SLOTS,
) -> None:
    if site not in w.local_created_seq_sites or site in w.escaped_seq_sites:
        publish_escaping_values(w, values)
    if values:
        w.local_seq_elems.setdefault(site, set()).update(values)
    if sync_slots and values_need_sync(w, values):
        w.local_seq_sync.setdefault(site, set()).update(sync_slots)
    w.solver.write(("elems", site), values)
    if count > 0:
        if count >= 2 or w.loop_depth > 0 or site not in w.local_created_seq_sites:
            mark = "*"
        else:
            assert isinstance(node, LOCATED)
            mark = f"{w.rel}:{node.lineno}:{node.col_offset}"
        w.local_seq_len_marks.setdefault(site, set()).add(mark)
        w.solver.write_origins(("seq_len", site), frozenset({mark}))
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
    w.iterate(response, node, iter_sync_slots=_EMPTY_SLOTS)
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


def subscript_store(
    w: Walker,
    receivers: Values,
    target: ast.Subscript,
    values: Values,
    *,
    value_sync_slots: FrozenSet[SyncSlot],
) -> None:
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
                sync_slots=value_sync_slots,
            )
        elif isinstance(receiver, Site):
            if isinstance(index, ast.Slice):
                rhs_vals, rhs_sync = w.iterate_sync(values, target, iter_sync_slots=value_sync_slots)
                add_elements(w, receiver, rhs_vals, target, count=iter_len_cap(w, values), sync_slots=rhs_sync)
            else:
                add_elements(w, receiver, values, target, count=0, sync_slots=value_sync_slots)


def write_defaults(w: Walker, function: FunctionInfo) -> None:
    """默认实参在定义点求值存入 ``default_val_key``，仅在实际缺省绑定或函数逃逸时注入 ``param_key``。"""
    signature = function.signature
    assert signature is not None
    for name, default in signature.defaults.items():
        vals = w.ev(default)
        publish_escaping_values(w, vals)
        w.solver.write(default_val_key(function.qual, name), vals)
