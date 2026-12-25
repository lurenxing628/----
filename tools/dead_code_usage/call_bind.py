"""统一实参包绑定：将 ``CallPack`` 一次性绑定到 ``Signature``，产出公开 ``Binding`` 与精确形参槽。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .binder import ArgOrigin, Binding, Signature
from .values import (
    EMPTY,
    KEYMAP_EMPTY,
    MAX_PARTIAL_ARGS,
    SLOT_ABSENT,
    SLOT_BOTTOM,
    KeyMap,
    PosItem,
    SeqT,
    Slot,
    Tup,
    Values,
    join,
    keymap_overlay,
    make_keymap,
    slot_combine,
    slot_join,
    slot_present,
)


@dataclass(frozen=True)
class CallPack:
    """一次调用（直接 AST、偏函数合并或库合成调用）的唯一实参表示。"""

    pos: Tuple[PosItem, ...]
    keywords: KeyMap
    exact_kw: bool = True
    has_star_syntax: bool = False
    direct_kw_spread: bool = False
    same_layer_dup: bool = False


@dataclass(frozen=True)
class BoundCall:
    """``bind_call_pack`` 的唯一输出：同时供公开 ``Binding``、用户函数传播与外部 API 消费。"""

    binding: Binding
    slots: Dict[str, Slot]
    var_pos_items: Tuple[PosItem, ...]
    var_pos_variants: Optional[Tuple[Tuple[Slot, ...], ...]]
    var_kw_map: KeyMap
    var_kw_exact: bool

    def slot(self, name: str) -> Slot:
        return self.slots[name]

    def values(self, name: str) -> Values:
        return self.slots[name].values


def expand_pos_variants(pos: Tuple[PosItem, ...]) -> Optional[Tuple[Tuple[Slot, ...], ...]]:
    """共用位置星号展开：任一星号段未就绪返 ``()``，超预算或不定长返 ``None``，否则返精确变体元组。"""
    if not any(item.starred for item in pos):
        return (tuple(item.slot for item in pos),)
    variants: List[Tuple[Slot, ...]] = [()]
    for item in pos:
        if not item.starred:
            variants = [(*row, item.slot) for row in variants]
            continue
        if item.tuple_variants is None:
            return None
        if not item.tuple_variants:
            return ()
        next_variants: List[Tuple[Slot, ...]] = []
        for row in variants:
            for extra in item.tuple_variants:
                next_variants.append((*row, *extra))
                if len(next_variants) > MAX_PARTIAL_ARGS:
                    return None
        variants = next_variants
    return tuple(variants)


def _bind_exact_variants(
    signature: Signature, positional: Sequence[str], variants: Tuple[Tuple[Slot, ...], ...]
) -> Tuple[Dict[str, Slot], Tuple[PosItem, ...], Optional[Tuple[Tuple[Slot, ...], ...]], bool]:
    pos_slots: Dict[str, Slot] = {name: SLOT_BOTTOM for name in positional}
    if not variants:
        var_items = (PosItem(SLOT_BOTTOM, starred=True, tuple_variants=()),) if signature.vararg is not None else ()
        return pos_slots, var_items, (() if signature.vararg is not None else None), True
    var_variants: List[Tuple[Slot, ...]] = []
    overflow = False
    plen = len(positional)
    for row in variants:
        for idx, name in enumerate(positional):
            pos_slots[name] = slot_join(pos_slots[name], row[idx] if idx < len(row) else SLOT_ABSENT)
        if len(row) > plen:
            if signature.vararg is not None:
                var_variants.append(row[plen:])
            else:
                overflow = True
        elif signature.vararg is not None:
            var_variants.append(())
    var_items_list: List[PosItem] = []
    if len(var_variants) == 1:
        var_items_list = [PosItem(s) for s in var_variants[0]]
    elif var_variants:
        merged_tail = SLOT_BOTTOM
        for row in var_variants:
            for s in row:
                merged_tail = slot_join(merged_tail, s)
        var_items_list = [PosItem(merged_tail, starred=True, tuple_variants=tuple(var_variants))]
    return pos_slots, tuple(var_items_list), tuple(var_variants) if signature.vararg is not None else None, overflow


def _bind_positional(
    signature: Signature, positional: Sequence[str], pos: Tuple[PosItem, ...]
) -> Tuple[Dict[str, Slot], Tuple[PosItem, ...], Optional[Tuple[Tuple[Slot, ...], ...]], bool]:
    variants = expand_pos_variants(pos)
    if variants is not None:
        return _bind_exact_variants(signature, positional, variants)
    pos_slots: Dict[str, Slot] = {name: SLOT_ABSENT for name in positional}
    var_items: List[PosItem] = []
    plain, spread, overflow = 0, False, False
    for item in pos:
        spread = spread or item.starred
        if plain < len(positional):
            if not spread:
                pos_slots[positional[plain]] = item.slot
            else:
                for name in positional[plain:]:
                    pos_slots[name] = slot_join(pos_slots[name], item.slot)
                if signature.vararg is not None:
                    var_items.append(item)
        elif signature.vararg is not None:
            var_items.append(item)
        else:
            overflow = True
        if not item.starred:
            plain += 1
    return pos_slots, tuple(var_items), None, spread or overflow


def _remaining_kwargs(signature: Signature, keywords: KeyMap, consumed_kw: Set[str]) -> Tuple[KeyMap, bool]:
    overflow = False
    rem_entries: Dict[str, Slot] = {}
    for k, s in keywords.entries:
        if k in consumed_kw:
            continue
        if signature.kwarg is not None:
            rem_entries[k] = s
        elif s.present:
            overflow = True
    if keywords.default.present and signature.kwarg is None:
        overflow = True
    var_kw_map = make_keymap(rem_entries, keywords.default) if signature.kwarg is not None else KEYMAP_EMPTY
    return var_kw_map, overflow


def _slot_to_origin(slot: Slot) -> ArgOrigin:
    ordered = tuple(sorted(slot.sources, key=lambda s: (s.rel, s.expr.lineno, s.expr.col_offset)))
    return ArgOrigin(ordered, slot.has_synthetic)


def is_keymap_exact(km: KeyMap) -> bool:
    if km.default.present or km.default.is_bottom:
        return False
    return all(not ((s.present and s.absent) or s.is_bottom) for _k, s in km.entries)


def bind_call_pack(
    signature: Signature,
    pack: CallPack,
    *,
    bound: bool = False,
    receiver: Optional[Slot] = None,
) -> BoundCall:
    """一次性将 ``CallPack`` 绑定到 ``signature``，统一接管隐式 ``receiver``（含纯 ``*args`` 方法），
    产出公开 ``Binding`` 与精确形参槽。"""
    is_bound = bound or receiver is not None
    recv_slot = receiver if receiver is not None else (slot_present(EMPTY) if is_bound else None)
    positional = list(signature.positional)
    receiver_name: Optional[str] = None
    effective_pos = pack.pos
    missing_receiver_slot = False
    if recv_slot is not None:
        if positional:
            receiver_name = positional.pop(0)
        elif signature.vararg is not None:
            effective_pos = (PosItem(recv_slot), *pack.pos)
        else:
            missing_receiver_slot = True
    decidable = (
        signature.exact
        and not missing_receiver_slot
        and pack.exact_kw
        and not pack.same_layer_dup
        and not pack.has_star_syntax
        and not pack.direct_kw_spread
        and is_keymap_exact(pack.keywords)
    )
    pos_slots, var_pos_items, var_pos_variants, pos_ambiguous = _bind_positional(signature, positional, effective_pos)
    if pos_ambiguous:
        decidable = False
    by_keyword = set(signature.positional[signature.posonly_count :]) | set(signature.kwonly)
    if receiver_name is not None and receiver_name in by_keyword and pack.keywords.get(receiver_name).present:
        decidable = False

    all_names = [*positional, *signature.kwonly]
    final_slots: Dict[str, Slot] = {}
    if receiver_name is not None and recv_slot is not None:
        final_slots[receiver_name] = recv_slot
    for name in all_names:
        pslot = pos_slots.get(name, SLOT_ABSENT)
        if name in by_keyword and name != receiver_name:
            slot, dup = slot_combine(pslot, pack.keywords.get(name))
            if dup:
                decidable = False
            final_slots[name] = slot
        else:
            final_slots[name] = pslot

    consumed_kw = by_keyword - ({receiver_name} if receiver_name is not None else set())
    var_kw_map, kw_overflow = _remaining_kwargs(signature, pack.keywords, consumed_kw)
    if kw_overflow:
        decidable = False

    binding = _build_binding(signature, receiver_name, all_names, final_slots, var_pos_items, var_kw_map, decidable)
    return BoundCall(
        binding=binding,
        slots=final_slots,
        var_pos_items=var_pos_items,
        var_pos_variants=var_pos_variants,
        var_kw_map=var_kw_map,
        var_kw_exact=pack.exact_kw and not pack.same_layer_dup,
    )


def _build_binding(
    signature: Signature,
    receiver: Optional[str],
    all_names: Sequence[str],
    final_slots: Dict[str, Slot],
    var_pos_items: Tuple[PosItem, ...],
    var_kw_map: KeyMap,
    decidable: bool,
) -> Binding:
    arguments: List[Tuple[str, ArgOrigin]] = []
    defaulted: List[str] = []
    for name in all_names:
        slot = final_slots[name]
        if slot.present:
            arguments.append((name, _slot_to_origin(slot)))
            if slot.absent:
                decidable = False
        elif slot.absent and name in signature.defaults:
            defaulted.append(name)
        else:
            decidable = False
    var_pos_origins = tuple(_slot_to_origin(item.slot) for item in var_pos_items if item.slot.present)
    var_kw_origins = tuple((k, _slot_to_origin(s)) for k, s in var_kw_map.entries if s.present)
    return Binding(
        decidable=decidable,
        receiver=receiver,
        arguments=tuple(arguments),
        defaulted=tuple(defaulted),
        var_positional=var_pos_origins,
        var_keyword=var_kw_origins,
    )


def vararg_value(bound: BoundCall) -> Values:
    """把绑定落入 ``*args`` 的位置实参转为抽象值：未就绪返 ``EMPTY``，已知精确元数保 ``Tup``（带槽），不定长退 ``SeqT``。"""
    if bound.var_pos_variants is not None:
        if not bound.var_pos_variants:
            return EMPTY
        return frozenset(Tup(tuple(slot.values for slot in row), tuple(row)) for row in bound.var_pos_variants)
    present_items = [item for item in bound.var_pos_items if item.slot.present]
    if not present_items:
        return EMPTY
    return frozenset({SeqT(join(*(item.slot.values for item in present_items)))})


def merge_call_pack(early_pos: Tuple[PosItem, ...], early_kw: KeyMap, early_exact: bool, call: CallPack) -> CallPack:
    """跨层合并（用于 ``functools.partial`` 叠加或调用）：位置拼接，关键字走单调 ``keymap_overlay``。"""
    return CallPack(
        pos=early_pos + call.pos,
        keywords=keymap_overlay(early_kw, call.keywords),
        exact_kw=early_exact and call.exact_kw,
        has_star_syntax=call.has_star_syntax or any(item.starred for item in early_pos),
        direct_kw_spread=False,
        same_layer_dup=call.same_layer_dup,
    )
