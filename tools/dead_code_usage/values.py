"""类型传播里的抽象值、有真实来源的实参槽与单调按键映射代数。

每个键或实参槽表示为单调格元素 ``Slot``：
- ``present=False, absent=False``：未就绪（∅）
- ``present=False, absent=True``：确定缺失（{ABSENT}）
- ``present=True,  absent=False``：确定存在（{Arg}）
- ``present=True,  absent=True``：可选（{Arg, ABSENT}）

显式传入的 ``None`` 单独以 ``NONE_VAL`` 保存在 ``values`` 中，绝不混同 ``ABSENT``。
分支汇合用 ``slot_join``（集合并集），后层覆盖用 ``slot_overlay``（满足单调性、结合律、分配律与单位元 ``SLOT_ABSENT``），
同层不覆盖合并用 ``slot_combine``。
"""

from __future__ import annotations

import ast
import functools
from dataclasses import dataclass
from typing import AbstractSet, Dict, FrozenSet, List, Optional, Sequence, Tuple, Union

from .binder import ArgSource
from .protocols import ExternalSymbols

MAX_DEPTH = 3
MAX_PARTIAL_ARGS = 8
MAX_ARG_SOURCES = 16
MAX_MAP_KEYS = 64
SyncSlot = Tuple[
    str, str, str
]  # ("param", qual, param_name) | ("param_data", qual, tag) | ("field", cid, attr) | ("gen", rel, span)
GenKey = Tuple[str, int, int, int]  # (rel, lineno, col_offset, end_col_offset)


@dataclass(frozen=True)
class NoneVal:
    """显式 ``None`` 字面量值，供 ``sorted(..., key=None)`` 与条件 ``None`` 区分缺失与显式空。"""


@dataclass(frozen=True)
class Inst:
    """仓库类的实例；cls 是类标识 ``rel::ClassName``。"""

    cls: str


@dataclass(frozen=True)
class ClassObj:
    """仓库类对象本身（类名、``cls``、``Type[X]``）。"""

    cls: str


@dataclass(frozen=True)
class Func:
    """函数值：模块函数、嵌套函数、lambda、静态方法，或经类对象取到的未绑定方法。"""

    qual: str


@dataclass(frozen=True)
class Method:
    """绑定方法：receiver 是绑定的实例或类对象（类方法）。"""

    qual: str
    receiver: Value


@dataclass(frozen=True)
class ModuleRef:
    name: str


@dataclass(frozen=True)
class ExternalRef:
    """仓库外的符号（含 ``builtins.*``）；name 是 ``protocols`` 给出的统一身份：同一个真实模块或类只有一个。"""

    name: str


@dataclass(frozen=True)
class ExternalInst:
    """仓库外的类的实例（以外部类作注解，或调用外部类得到）；symbol 是该类的外部符号，只由 ``external_instance`` 构造。"""

    symbol: str


@dataclass(frozen=True)
class Slot:
    """单个键或实参槽的单调格元素。"""

    present: bool = False
    absent: bool = False
    values: FrozenSet[Value] = frozenset()
    sources: FrozenSet[ArgSource] = frozenset()
    has_synthetic: bool = False
    non_none: bool = False
    sync_slots: FrozenSet[SyncSlot] = frozenset()

    @property
    def is_bottom(self) -> bool:
        return not self.present and not self.absent

    @property
    def has_none(self) -> bool:
        return NONE_VAL in self.values

    def const_strs(self) -> FrozenSet[str]:
        """该槽所有真实来源中的常量字符串字面量。"""
        found = set()
        for src in self.sources:
            if isinstance(src.expr, ast.Constant) and isinstance(src.expr.value, str):
                found.add(src.expr.value)
        return frozenset(found)


@dataclass(frozen=True)
class KeyMap:
    """按键映射的抽象值：显式已知键到 ``Slot`` 的有序表 + 其他键的默认 ``Slot``。"""

    entries: Tuple[Tuple[str, Slot], ...] = ()
    default: Slot = Slot()

    def get(self, key: str) -> Slot:
        for name, slot in self.entries:
            if name == key:
                return slot
        return self.default

    def all_values(self) -> Values:
        parts = [slot.values for _name, slot in self.entries if slot.values]
        if self.default.present and self.default.values:
            parts.append(self.default.values)
        return join(*parts) if parts else EMPTY


@dataclass(frozen=True)
class SeqT:
    elems: FrozenSet[Value]


@dataclass(frozen=True)
class MapT:
    keys: FrozenSet[Value]
    values: FrozenSet[Value]


@dataclass(frozen=True)
class Tup:
    items: Tuple[FrozenSet[Value], ...]
    slots: Tuple[Slot, ...] = ()


@dataclass(frozen=True)
class Site:
    """字面量或推导式在源码里的位置；kind 是 list / set / dict。"""

    rel: str
    line: int
    col: int
    kind: str


@dataclass(frozen=True)
class SuperV:
    """``super()``：owner 是写下它的类，查找从 owner 之后的 MRO 开始。"""

    owner: str
    receivers: FrozenSet[Value]


@dataclass(frozen=True)
class CallableT:
    """``Callable[..., R]`` 注解：调用得到 returns。"""

    returns: FrozenSet[Value]


@dataclass(frozen=True)
class PosItem:
    """统一实参包与 ``PartialV`` 共用的单个位置实参项。

    starred=True 时 ``tuple_variants`` 区分三种语义：
    - ``()``：未就绪（尚未有任何元组或序列值到达）
    - ``((),)``：确定收到 0 个位置实参
    - ``None``：真不定长序列
    """

    slot: Slot
    starred: bool = False
    tuple_variants: Optional[Tuple[Tuple[Slot, ...], ...]] = None


@dataclass(frozen=True)
class PartialV:
    """``functools.partial`` 产生的偏函数：被包装可调用值、预绑定位置实参、预绑定按键映射与精确形状标记。"""

    func: Value
    args: Tuple[PosItem, ...]
    keywords: KeyMap
    exact_kw: bool = True
    func_sync_slots: FrozenSet[SyncSlot] = frozenset()


@dataclass(frozen=True)
class LazyIter:
    """惰性高阶迭代器（``map`` / ``filter`` / ``enumerate`` / ``zip`` / 双参 ``iter`` / 生成器表达式）：仅在消费迭代时触发回调与自由变量投递。"""

    op: str
    func_slot: Slot
    arg_slots: Tuple[Slot, ...]
    gen_key: Optional[GenKey] = None


@dataclass(frozen=True)
class ContainerMethod:
    """容器对象的绑定方法值（如 ``d.get``、``xs.append``），由 ``Walker.attribute_load`` 统一产出。"""

    name: str
    receivers: FrozenSet[Value]
    only_receiver: bool


@dataclass(frozen=True)
class DictView:
    """字典动态视图（``d.keys()`` / ``d.values()`` / ``d.items()``），推迟到消费/推进时读取最新字典状态。"""

    kind: str  # "keys" | "values" | "items"
    sites: FrozenSet[Site]


@dataclass(frozen=True)
class ManySites:
    """拓宽结果：一组取值里的字面量位置超过 MAX_SITES 个时合成这一个容器。"""


Value = Union[
    NoneVal,
    Inst,
    ClassObj,
    Func,
    Method,
    ModuleRef,
    ExternalRef,
    ExternalInst,
    SeqT,
    MapT,
    KeyMap,
    Tup,
    Site,
    SuperV,
    CallableT,
    PartialV,
    LazyIter,
    ContainerMethod,
    DictView,
    ManySites,
]
Values = FrozenSet[Value]
EMPTY: Values = frozenset()
NONE_VAL = NoneVal()
SLOT_BOTTOM = Slot()
SLOT_ABSENT = Slot(absent=True)
KEYMAP_BOTTOM = KeyMap((), SLOT_BOTTOM)
KEYMAP_EMPTY = KeyMap((), SLOT_ABSENT)
MANY_SITES = ManySites()
MAX_SITES = 8
_STRUCTURAL = frozenset({SeqT, MapT, KeyMap, Tup, CallableT, PartialV, LazyIter, ContainerMethod, DictView})


def _merge_sources(
    left: FrozenSet[ArgSource], right: FrozenSet[ArgSource], synthetic: bool
) -> Tuple[FrozenSet[ArgSource], bool]:
    merged = left | right
    if len(merged) <= MAX_ARG_SOURCES:
        return merged, synthetic
    return frozenset(sorted(merged, key=lambda s: (s.rel, s.expr.lineno, s.expr.col_offset))[:MAX_ARG_SOURCES]), True


def slot_present(
    values: Values,
    *,
    source: Optional[ArgSource] = None,
    non_none: bool = False,
    sync_slots: FrozenSet[SyncSlot] = frozenset(),
) -> Slot:
    eff_non_none = non_none or bool(values - {NONE_VAL})
    if source is None:
        return Slot(
            present=True,
            absent=False,
            values=values,
            sources=frozenset(),
            has_synthetic=True,
            non_none=eff_non_none,
            sync_slots=sync_slots,
        )
    return Slot(
        present=True,
        absent=False,
        values=values,
        sources=frozenset({source}),
        has_synthetic=False,
        non_none=eff_non_none,
        sync_slots=sync_slots,
    )


def slot_join(left: Slot, right: Slot) -> Slot:
    if left is right or right == SLOT_BOTTOM:
        return left
    if left == SLOT_BOTTOM:
        return right
    sources, has_syn = _merge_sources(left.sources, right.sources, left.has_synthetic or right.has_synthetic)
    return Slot(
        present=left.present or right.present,
        absent=left.absent or right.absent,
        values=join(left.values, right.values),
        sources=sources,
        has_synthetic=has_syn,
        non_none=left.non_none or right.non_none,
        sync_slots=left.sync_slots | right.sync_slots,
    )


def slot_overlay(left: Slot, right: Slot) -> Slot:
    """后层覆盖前层：``(R - {ABSENT}) | (L if ABSENT in R else ∅)``。"""
    if not right.absent:
        return right
    right_only = Slot(
        present=right.present,
        absent=False,
        values=right.values,
        sources=right.sources,
        has_synthetic=right.has_synthetic,
        non_none=right.non_none,
        sync_slots=right.sync_slots,
    )
    return slot_join(right_only, left)


def slot_combine(left: Slot, right: Slot) -> Tuple[Slot, bool]:
    """同层不覆盖合并（重复提供视为冲突但保守保并集；未就绪不提前标缺省）。"""
    conflict = left.present and right.present
    present = left.present or right.present
    absent = left.absent and right.absent
    if not present:
        return (SLOT_ABSENT if absent else SLOT_BOTTOM), False
    sources, has_syn = _merge_sources(left.sources, right.sources, left.has_synthetic or right.has_synthetic)
    merged = Slot(
        present=True,
        absent=absent,
        values=join(left.values, right.values),
        sources=sources,
        has_synthetic=has_syn,
        non_none=left.non_none or right.non_none,
        sync_slots=left.sync_slots | right.sync_slots,
    )
    return merged, conflict


def make_keymap(mapping: Dict[str, Slot], default: Slot) -> KeyMap:
    """构造规范化 KeyMap：剔除与 default 完全一致的冗余显式项，超限时折叠进 default。"""
    pruned = {k: v for k, v in mapping.items() if v != default}
    if len(pruned) > MAX_MAP_KEYS:
        keys = sorted(pruned)
        kept = {k: pruned[k] for k in keys[:MAX_MAP_KEYS]}
        for k in keys[MAX_MAP_KEYS:]:
            default = slot_join(default, pruned[k])
        pruned = {k: v for k, v in kept.items() if v != default}
    return KeyMap(tuple(sorted(pruned.items())), default)


def keymap_join(left: KeyMap, right: KeyMap) -> KeyMap:
    if left == right or right == KEYMAP_BOTTOM:
        return left
    if left == KEYMAP_BOTTOM:
        return right
    keys = {k for k, _ in left.entries} | {k for k, _ in right.entries}
    merged = {k: slot_join(left.get(k), right.get(k)) for k in keys}
    return make_keymap(merged, slot_join(left.default, right.default))


def keymap_overlay(left: KeyMap, right: KeyMap) -> KeyMap:
    if right == KEYMAP_EMPTY:
        return left
    keys = {k for k, _ in left.entries} | {k for k, _ in right.entries}
    merged = {k: slot_overlay(left.get(k), right.get(k)) for k in keys}
    return make_keymap(merged, slot_overlay(left.default, right.default))


def keymap_combine(left: KeyMap, right: KeyMap) -> Tuple[KeyMap, bool]:
    if right == KEYMAP_EMPTY:
        return left, False
    if left == KEYMAP_EMPTY:
        return right, False
    keys = {k for k, _ in left.entries} | {k for k, _ in right.entries}
    merged: Dict[str, Slot] = {}
    conflict = False
    for k in keys:
        slot, hit = slot_combine(left.get(k), right.get(k))
        merged[k] = slot
        if hit:
            conflict = True
    default, def_hit = slot_combine(left.default, right.default)
    if def_hit:
        conflict = True
    return make_keymap(merged, default), conflict


def keymap_from_unknown(values: Values, *, sync_slots: FrozenSet[SyncSlot] = frozenset()) -> KeyMap:
    """来自 ``MapT`` 或未知键迭代的映射：每个键都可能存在（值为 values）也可能缺失。"""
    return KeyMap(
        (),
        Slot(
            present=True,
            absent=True,
            values=values,
            sources=frozenset(),
            has_synthetic=True,
            sync_slots=sync_slots,
        ),
    )


def _cap_slot(slot: Slot, depth: int) -> Slot:
    if not slot.values:
        return slot
    return Slot(
        present=slot.present,
        absent=slot.absent,
        values=_normalize(slot.values, depth - 1),
        sources=slot.sources,
        has_synthetic=slot.has_synthetic,
        non_none=slot.non_none,
        sync_slots=slot.sync_slots,
    )


def _cap_keymap(km: KeyMap, depth: int) -> KeyMap:
    return make_keymap({k: _cap_slot(s, depth) for k, s in km.entries}, _cap_slot(km.default, depth))


def external_instance(externals: ExternalSymbols, symbol: str) -> Values:
    """外部符号 symbol 的实例：它在本解释器里是可确认的类时给 ``ExternalInst``，否则类型未知（空）。"""
    return frozenset({ExternalInst(symbol)}) if externals.mro(symbol) else EMPTY


def with_members(values: Values) -> Values:
    """会跟踪成员的那部分取值：仓库外的值与显式 None 不跟踪成员。"""
    return frozenset(value for value in values if not isinstance(value, (ExternalInst, NoneVal)))


def cap_partial_args(args: Tuple[PosItem, ...]) -> Tuple[PosItem, ...]:
    """限制 ``PartialV`` 预绑定位置实参长度，超限部分折叠为末尾一项带 ``*`` 展开标记的值集以保证收敛。"""
    if len(args) <= MAX_PARTIAL_ARGS:
        return args
    head = args[: MAX_PARTIAL_ARGS - 1]
    tail = SLOT_BOTTOM
    for arg in args[MAX_PARTIAL_ARGS - 1 :]:
        tail = slot_join(tail, arg.slot)
    return (*head, PosItem(tail, starred=True))


def join(*groups: AbstractSet[Value]) -> Values:
    """合并多组值：结构容器按种类合并元素，嵌套超过 MAX_DEPTH 层的内容丢弃，字面量位置过多时拓宽为 MANY_SITES。"""
    count = len(groups)
    if count == 0:
        return EMPTY
    if count == 1:
        first = groups[0]
        if not first:
            return EMPTY
        return first if isinstance(first, frozenset) else _normalize(frozenset(first), MAX_DEPTH)
    if count == 2:
        left, right = groups
        if not left:
            if not right:
                return EMPTY
            return right if isinstance(right, frozenset) else _normalize(frozenset(right), MAX_DEPTH)
        if not right:
            return left if isinstance(left, frozenset) else _normalize(frozenset(left), MAX_DEPTH)
        if isinstance(left, frozenset) and right <= left:
            return left
        if isinstance(right, frozenset) and left <= right:
            return right
        return _normalize(frozenset(left) | right, MAX_DEPTH)
    present = [group for group in groups if group]
    if not present:
        return EMPTY
    if len(present) == 1 and isinstance(present[0], frozenset):
        return present[0]
    return _normalize(frozenset().union(*present), MAX_DEPTH)


def normalize(values: Values) -> Values:
    return _normalize(values, MAX_DEPTH)


@functools.lru_cache(maxsize=1 << 16)
def _normalize(union: Values, depth: int) -> Values:
    structural = []
    sites = []
    for value in union:
        kind = type(value)
        if kind in _STRUCTURAL:
            structural.append(value)
        elif kind is Site:
            sites.append(value)
    if structural:
        parts = frozenset(structural)
        union = (union - parts) | _merge_structural(parts, depth)
    if sites and (MANY_SITES in union or len(sites) > MAX_SITES):
        union = (union - frozenset(sites)) | {MANY_SITES}
    return union


def _merge_structural(values: FrozenSet[Value], depth: int) -> Values:
    """同种结构容器合成一个。"""
    if depth <= 0:
        return EMPTY
    seq: List[Values] = []
    map_keys: List[Values] = []
    map_values: List[Values] = []
    keymaps: List[KeyMap] = []
    tuples: Dict[int, List[Tup]] = {}
    callables: List[Values] = []
    partials: Dict[Tuple[Value, Tuple[bool, ...]], List[PartialV]] = {}
    lazy_iters: Dict[Tuple[str, int, Optional[GenKey]], List[LazyIter]] = {}
    container_methods: Dict[str, List[ContainerMethod]] = {}
    dict_views: Dict[str, List[FrozenSet[Site]]] = {}
    for value in values:
        if isinstance(value, SeqT):
            seq.append(value.elems)
        elif isinstance(value, MapT):
            map_keys.append(value.keys)
            map_values.append(value.values)
        elif isinstance(value, KeyMap):
            keymaps.append(value)
        elif isinstance(value, Tup):
            tuples.setdefault(len(value.items), []).append(value)
        elif isinstance(value, CallableT):
            callables.append(value.returns)
        elif isinstance(value, PartialV):
            shape = (value.func, tuple(arg.starred for arg in value.args))
            partials.setdefault(shape, []).append(value)
        elif isinstance(value, LazyIter):
            lazy_iters.setdefault((value.op, len(value.arg_slots), value.gen_key), []).append(value)
        elif isinstance(value, ContainerMethod):
            container_methods.setdefault(value.name, []).append(value)
        elif isinstance(value, DictView):
            dict_views.setdefault(value.kind, []).append(value.sites)
    merged: List[Value] = []
    if seq:
        merged.append(SeqT(_capped(seq, depth)))
    if map_keys:
        merged.append(MapT(_capped(map_keys, depth), _capped(map_values, depth)))
    if keymaps:
        acc = keymaps[0]
        for km in keymaps[1:]:
            acc = keymap_join(acc, km)
        merged.append(_cap_keymap(acc, depth))
    for length, rows in tuples.items():
        merged.append(_merge_tuples(length, rows, depth))
    if callables:
        merged.append(CallableT(_capped(callables, depth)))
    for (func, star_shape), partial_rows in partials.items():
        merged_partial = _merge_partials(func, star_shape, partial_rows, depth)
        if merged_partial is not None:
            merged.append(merged_partial)
    for (op, arity, gen_key), lazy_rows in lazy_iters.items():
        func_acc = SLOT_BOTTOM
        for row in lazy_rows:
            func_acc = slot_join(func_acc, row.func_slot)
        merged_func_slot = _cap_slot(func_acc, depth)
        merged_slots = []
        for idx in range(arity):
            slot_acc = SLOT_BOTTOM
            for row in lazy_rows:
                slot_acc = slot_join(slot_acc, row.arg_slots[idx])
            merged_slots.append(_cap_slot(slot_acc, depth))
        merged.append(LazyIter(op, merged_func_slot, tuple(merged_slots), gen_key))
    for cm_name, cm_rows in container_methods.items():
        merged_recvs = _capped([row.receivers for row in cm_rows], depth)
        if merged_recvs:
            merged.append(ContainerMethod(cm_name, merged_recvs, all(row.only_receiver for row in cm_rows)))
    for view_kind, view_site_groups in dict_views.items():
        merged_sites = frozenset().union(*view_site_groups)
        if merged_sites:
            merged.append(DictView(view_kind, merged_sites))
    return frozenset(merged)


def _merge_tuples(length: int, rows: List[Tup], depth: int) -> Tup:
    items = tuple(_capped([row.items[index] for row in rows], depth) for index in range(length))
    if not any(row.slots for row in rows):
        return Tup(items)
    merged_slots: List[Slot] = []
    for index in range(length):
        acc = SLOT_BOTTOM
        for row in rows:
            cur = row.slots[index] if index < len(row.slots) else slot_present(row.items[index])
            acc = slot_join(acc, cur)
        merged_slots.append(_cap_slot(acc, depth))
    return Tup(items, tuple(merged_slots))


def _merge_variants(
    rows: Sequence[Optional[Tuple[Tuple[Slot, ...], ...]]], depth: int
) -> Optional[Tuple[Tuple[Slot, ...], ...]]:
    """合并多组星号变长实参的 ``tuple_variants``：任一不定长则退 ``None``，全未就绪保 ``()``，否则按长度合并。"""
    if any(v is None for v in rows):
        return None
    by_len: Dict[int, List[Tuple[Slot, ...]]] = {}
    for variants in rows:
        assert variants is not None
        for row in variants:
            by_len.setdefault(len(row), []).append(row)
    if not by_len:
        return ()
    if len(by_len) > MAX_PARTIAL_ARGS:
        return None
    merged_rows: List[Tuple[Slot, ...]] = []
    for length in sorted(by_len):
        group = by_len[length]
        slots = []
        for idx in range(length):
            acc = SLOT_BOTTOM
            for row in group:
                acc = slot_join(acc, row[idx])
            slots.append(_cap_slot(acc, depth))
        merged_rows.append(tuple(slots))
    return tuple(merged_rows)


def _merge_partials(
    func: Value, star_shape: Tuple[bool, ...], partial_rows: List[PartialV], depth: int
) -> Optional[PartialV]:
    merged_func = func
    if type(func) in _STRUCTURAL:
        capped_funcs = _capped([frozenset({func})], depth)
        if not capped_funcs:
            return None
        merged_func = next(iter(capped_funcs))
    merged_args: List[PosItem] = []
    for index, starred in enumerate(star_shape):
        acc = SLOT_BOTTOM
        for row in partial_rows:
            acc = slot_join(acc, row.args[index].slot)
        variants = _merge_variants([row.args[index].tuple_variants for row in partial_rows], depth) if starred else None
        merged_args.append(PosItem(_cap_slot(acc, depth), starred, variants))
    kw_acc = partial_rows[0].keywords
    exact_kw = partial_rows[0].exact_kw
    func_sync = partial_rows[0].func_sync_slots
    for row in partial_rows[1:]:
        kw_acc = keymap_join(kw_acc, row.keywords)
        exact_kw = exact_kw and row.exact_kw
        func_sync = func_sync | row.func_sync_slots
    return PartialV(merged_func, tuple(merged_args), _cap_keymap(kw_acc, depth), exact_kw, func_sync)


def _capped(groups: List[Values], depth: int) -> Values:
    return _normalize(frozenset().union(*groups), depth - 1)
