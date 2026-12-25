"""遍历时的名字帧与控制流快照结构：单元帧、局部字典状态、快照及循环/finally 出口栈帧。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from .program import ClassInfo, FunctionInfo
from .scope import Scope
from .values import EMPTY, KeyMap, Site, SyncSlot, Values, join, keymap_join

PARAM_CALL_NONE = 0
PARAM_CALL_MAY = 1
PARAM_CALL_DEF = 2


class Frame:
    __slots__ = (
        "scope",
        "names",
        "var_origins",
        "param_aliases",
        "sync_slots",
        "maybe_unbound",
        "source_qual",
        "cls",
        "function",
    )

    def __init__(
        self, scope: Scope, source_qual: str, cls: Optional[ClassInfo] = None, function: Optional[FunctionInfo] = None
    ) -> None:
        self.scope = scope
        self.names: Dict[str, Values] = {}
        self.var_origins: Dict[str, FrozenSet[str]] = {}
        self.param_aliases: Dict[str, FrozenSet[str]] = {}
        self.sync_slots: Dict[str, FrozenSet[SyncSlot]] = {}
        self.maybe_unbound: Set[str] = set()
        self.source_qual = source_qual
        self.cls = cls
        self.function = function


@dataclass(frozen=True)
class DictState:
    """局部可写字典的单一流敏感状态：映射、键集合、是否已逃逸、是否摘要对象（循环重复分配）。"""

    mapping: KeyMap
    keys: Values = EMPTY
    escaped: bool = False
    summary: bool = False


@dataclass(frozen=True)
class FrameSnap:
    names: Dict[str, Values]
    origins: Dict[str, FrozenSet[str]]
    maybe_unbound: FrozenSet[str]
    param_aliases: Dict[str, FrozenSet[str]] = field(default_factory=dict)
    sync_slots: Dict[str, FrozenSet[SyncSlot]] = field(default_factory=dict)


@dataclass(frozen=True)
class NonlocalWrite:
    """函数体内对某外层 ``nonlocal`` 变量的单调写回效果（区分确定覆盖与分支可能写）。"""

    values: Values
    origins: FrozenSet[str] = frozenset()
    definite: bool = True


@dataclass(frozen=True)
class Snapshot:
    frames: Tuple[FrameSnap, ...]
    dicts: Dict[Site, DictState]
    nl_writes: Dict[Tuple[int, str], NonlocalWrite] = field(default_factory=dict)
    def_called_params: FrozenSet[str] = frozenset()


@dataclass
class LoopExits:
    breaks: List[Snapshot] = field(default_factory=list)
    continues: List[Snapshot] = field(default_factory=list)


@dataclass
class TryFinallyFrame:
    loop_depth: int
    returns: List[Tuple[Optional[Values], Snapshot]] = field(default_factory=list)
    breaks: List[Snapshot] = field(default_factory=list)
    continues: List[Snapshot] = field(default_factory=list)


def merge_nonlocal_maps(
    maps: Sequence[Dict[Tuple[int, str], NonlocalWrite]],
) -> Dict[Tuple[int, str], NonlocalWrite]:
    if not maps:
        return {}
    if len(maps) == 1:
        return dict(maps[0])
    all_keys: Set[Tuple[int, str]] = set()
    for item in maps:
        all_keys.update(item.keys())
    if not all_keys:
        return {}
    merged: Dict[Tuple[int, str], NonlocalWrite] = {}
    for key in all_keys:
        present = [item[key] for item in maps if key in item]
        definite = len(present) == len(maps) and all(eff.definite for eff in present)
        vals = join(*(eff.values for eff in present))
        origs = frozenset().union(*(eff.origins for eff in present))
        merged[key] = NonlocalWrite(vals, origs, definite)
    return merged


def merge_dict_states(left: DictState, right: DictState) -> DictState:
    if left is right:
        return left
    return DictState(
        mapping=keymap_join(left.mapping, right.mapping),
        keys=join(left.keys, right.keys),
        escaped=left.escaped or right.escaped,
        summary=left.summary or right.summary,
    )


def param_names(function: FunctionInfo) -> Set[str]:
    args = function.args
    names = {arg.arg for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]}
    for arg in (args.vararg, args.kwarg):
        if arg is not None:
            names.add(arg.arg)
    return names
