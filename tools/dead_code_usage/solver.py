"""类型传播的不动点求解：最小堆工作表 + 读依赖 + 按需自由变量投递 + 变量来源传播。

传播状态全部是只增不减的单调格：
- 形参 ``param_key``、默认值 ``default_val_key``、返回值 ``return_key``
- 实例字段 ``field_key``、类属性 ``class_attr_key``
- 模块终态导出 ``export_global_key``、按需投递自由变量 ``free_var_key``、逃逸闭包出口 ``closure_exit_key``
- 变量来源 ``export_origin_key`` / ``free_origin_key``
"""

from __future__ import annotations

import ast
from collections import defaultdict
from heapq import heappop, heappush
from typing import TYPE_CHECKING, Callable, Dict, FrozenSet, Hashable, List, Optional, Set, Tuple, Type, Union

from .ast_nodes import FUNCTION_NODES
from .frames import PARAM_CALL_DEF, PARAM_CALL_MAY, PARAM_CALL_NONE, NonlocalWrite, SyncSlot
from .imports import ModuleInfo
from .model import AttributeSite, Reference
from .program import (
    CACHED_PROPERTY,
    CLASSMETHOD,
    DELETER,
    GETTER,
    LAMBDA,
    METHOD,
    SETTER,
    STATIC,
    FunctionInfo,
    Program,
)
from .type_hints import annotation_values, function_type_comment, type_comment_values
from .values import EMPTY, ClassObj, Inst, MapT, SeqT, Values, join, normalize

if TYPE_CHECKING:
    from .walker import Walker

Unit = Union[ModuleInfo, FunctionInfo]
Key = Tuple[Hashable, ...]
MAX_WALKS_PER_UNIT = 1000


def param_key(qual: str, name: str) -> Key:
    return ("param", qual, name)


def default_val_key(qual: str, name: str) -> Key:
    return ("default_val", qual, name)


def return_key(qual: str) -> Key:
    return ("return", qual)


def field_key(cid: str, name: str) -> Key:
    """实例字段（``self.x = v``、裸注解 ``x: T``、dataclass 字段）。"""
    return ("field", cid, name)


def dyn_field_key(cid: str) -> Key:
    """动态属性名 ``setattr(obj, key, val)`` 写入的实例通配字段。"""
    return ("dyn_field", cid)


def class_attr_key(cid: str, name: str) -> Key:
    """类属性（类体有值赋值 ``x = v``、``Cls.x = v``），与实例字段物理分键。"""
    return ("class_attr", cid, name)


def export_global_key(rel: str, name: str) -> Key:
    """模块顶层终态导出（及函数内 ``global`` 写入）。"""
    return ("export_global", rel, name)


def free_var_key(qual: str, scope_id: int, name: str) -> Key:
    """真实调用点按需投递给仓内 callable ``qual`` 的活动自由变量值。"""
    return ("free_var", qual, scope_id, name)


def closure_exit_key(scope_id: int, name: str) -> Key:
    """闭包宿主（函数 / lambda / 推导式）返回或结束时的活动局部绑定，仅在闭包逃逸时读取。"""
    return ("closure_exit", scope_id, name)


def closure_exit_origin_key(scope_id: int, name: str) -> Key:
    """闭包宿主（函数 / lambda / 推导式）返回或结束时的变量来源集合，仅在闭包逃逸时读取。"""
    return ("closure_exit_origin", scope_id, name)


def field_default_key(cid: str, name: str) -> Key:
    """``@dataclass`` / ``NamedTuple`` 字段在类定义点求出的默认值。"""
    return ("field_default", cid, name)


def field_factory_key(cid: str, name: str) -> Key:
    """``@dataclass`` 字段的 ``default_factory`` 可调用体，仅在实例构造缺省或 ``init=False`` 时调用。"""
    return ("field_factory", cid, name)


def export_origin_key(rel: str, name: str) -> Key:
    """模块顶层终态导出的模块变量来源集合。"""
    return ("export_origin", rel, name)


def free_origin_key(qual: str, scope_id: int, name: str) -> Key:
    """真实调用点按需投递给仓内 callable ``qual`` 的自由变量来源集合。"""
    return ("free_origin", qual, scope_id, name)


class Solver:
    """单元表在构造时建好（模块在前，函数与 lambda 在后）。"""

    def __init__(self, program: Program, candidates: Optional[FrozenSet[str]] = None) -> None:
        self.candidates = candidates
        self.program = program
        self.values: Dict[Key, Values] = {}
        self.origins: Dict[Key, FrozenSet[str]] = {}
        self.readers: Dict[Key, Set[int]] = defaultdict(set)
        self.units: List[Unit] = [*program.modules.values(), *program.functions.values()]
        self.unit_id_by_qual: Dict[str, int] = {
            unit.qual: idx for idx, unit in enumerate(self.units) if isinstance(unit, FunctionInfo)
        }
        self.queue: List[int] = []
        self.queued: Set[int] = set()
        self.walks: Dict[int, int] = defaultdict(int)
        self.current = 0
        self.refs: Dict[int, List[Reference]] = {}
        self.unresolved: Dict[int, List[AttributeSite]] = {}
        self.pending: Dict[Key, Values] = {}
        self.pending_origins: Dict[Key, FrozenSet[str]] = {}
        self.needed_free_vars: Dict[str, Set[Tuple[int, str]]] = {}
        for fn in program.functions.values():
            self.needed_free_vars.setdefault(fn.qual, set()).update(fn.free_vars)
        self.callers_of: Dict[str, Set[int]] = defaultdict(set)
        self.escaped_funcs: Set[str] = set()
        self.cross_module_called: Set[str] = set()
        self.delivered_global_funcs: Set[Tuple[str, int, str]] = set()
        self.mutated_global_waiters: Set[int] = set()
        self.fallback_mutated_globals = False
        self.sync_call_slots: Set[SyncSlot] = set()
        self.sync_slot_edges: Dict[SyncSlot, Set[SyncSlot]] = defaultdict(set)
        self.sync_slot_waiters: Dict[SyncSlot, Set[int]] = defaultdict(set)
        self.sync_fields_by_cls: Dict[str, Set[str]] = defaultdict(set)
        self.nl_outs: Dict[str, Dict[Tuple[int, str], NonlocalWrite]] = {}
        self.pending_nl_outs: Dict[str, Dict[Tuple[int, str], NonlocalWrite]] = {}
        self.nl_readers: Dict[str, Set[int]] = defaultdict(set)
        self.param_called: Set[Tuple[str, str]] = set()
        self.param_uncall_exit: Set[Tuple[str, str]] = set()
        self.pending_param_called: Set[Tuple[str, str]] = set()
        self.pending_param_uncall_exit: Set[Tuple[str, str]] = set()
        self.param_call_readers: Dict[Tuple[str, str], Set[int]] = defaultdict(set)
        self.constructed_classes: Set[str] = set()
        self.open_dataclass_cids: Set[str] = set()
        self.seeded_self_quals: Set[str] = set()
        self._fn_attr_mentions_cache: Dict[str, FrozenSet[str]] = {}
        self.closure_scope_ids: FrozenSet[int] = frozenset(
            scope_id for fn in program.functions.values() for scope_id, _name in fn.free_vars
        )
        self._module_scope_rel: Dict[int, str] = {id(mod.tree): mod.rel for mod in program.modules.values()}
        self._scope_rel: Dict[int, str] = {
            scope_id: mod.rel for mod in program.modules.values() for scope_id in mod.scopes
        }
        self._func_ancestor_scopes: Dict[str, FrozenSet[int]] = {}
        for fn in program.functions.values():
            ancestors: Set[int] = set()
            cur = fn.scope
            while cur is not None:
                ancestors.add(id(cur.node))
                cur = cur.parent
            self._func_ancestor_scopes[fn.qual] = frozenset(ancestors)
        self._admitted: Set[int] = set()
        self._seed()

    def read(self, key: Key) -> Values:
        self.readers[key].add(self.current)
        return self.values.get(key, EMPTY)

    def write(self, key: Key, values: Values) -> None:
        if not values:
            return
        pending = self.pending.get(key)
        self.pending[key] = values if pending is None else pending | values

    def read_origins(self, key: Key) -> FrozenSet[str]:
        self.readers[key].add(self.current)
        return self.origins.get(key, frozenset())

    def write_origins(self, key: Key, items: FrozenSet[str]) -> None:
        if not items:
            return
        pending = self.pending_origins.get(key)
        self.pending_origins[key] = items if pending is None else pending | items

    def record_call_relation(self, caller_unit_id: int, callee_qual: str) -> Set[Tuple[int, str]]:
        """记录调用边，并按词法可达性将 ``callee_qual`` 所需自由变量需求反向传播至可达调用链上游。"""
        self.callers_of[callee_qual].add(caller_unit_id)
        callee_needs = self.needed_free_vars[callee_qual]
        caller_unit = self.units[caller_unit_id]
        callee_fn = self.program.by_qual[callee_qual]
        if caller_unit.rel != callee_fn.rel and callee_qual not in self.cross_module_called:
            self.cross_module_called.add(callee_qual)
            uid = self.unit_id_by_qual[callee_qual]
            if uid in self._admitted:
                self._enqueue(uid)
        if isinstance(caller_unit, FunctionInfo) and callee_needs:
            kept = {item for item in callee_needs if self.caller_can_supply(caller_unit, item[0])}
            caller_scope_id = id(caller_unit.node)
            further = {item for item in kept if item[0] != caller_scope_id}
            if further:
                self._propagate_free_needs(caller_unit.qual, further)
        return callee_needs

    def mark_sync_slot(self, slot: SyncSlot) -> None:
        """标记同步调用槽（形参或实例字段），并沿转发边反向扩散唤醒等待投递的调用方单元。"""
        work: List[SyncSlot] = [slot]
        while work:
            cur = work.pop()
            if cur in self.sync_call_slots:
                continue
            self.sync_call_slots.add(cur)
            if cur[0] == "field":
                self.sync_fields_by_cls[cur[1]].add(cur[2])
            for uid in self.sync_slot_waiters.get(cur, ()):
                if uid in self._admitted:
                    self._enqueue(uid)
            for src in self.sync_slot_edges.get(cur, ()):
                if src not in self.sync_call_slots:
                    work.append(src)

    def link_sync_slot(self, src_slot: SyncSlot, dst_slot: SyncSlot) -> None:
        """登记形参/字段同步转发边；若目标槽已标记同步调用则立即反向激活源槽。"""
        if src_slot == dst_slot:
            return
        self.sync_slot_edges[dst_slot].add(src_slot)
        if dst_slot in self.sync_call_slots:
            self.mark_sync_slot(src_slot)

    def watch_sync_slot(self, slot: SyncSlot, unit_id: int) -> bool:
        """登记调用方/写入方单元等待该槽变为同步调用槽，并返回当前是否已激活。"""
        self.sync_slot_waiters[slot].add(unit_id)
        return slot in self.sync_call_slots

    def read_nonlocal_out(self, qual: str) -> Dict[Tuple[int, str], NonlocalWrite]:
        self.nl_readers[qual].add(self.current)
        return self.nl_outs.get(qual, {})

    def write_nonlocal_out(self, qual: str, scope_id: int, name: str, effect: NonlocalWrite) -> None:
        self.pending_nl_outs.setdefault(qual, {})[(scope_id, name)] = effect

    def read_param_call_mode(self, qual: str, pname: str) -> int:
        key = (qual, pname)
        self.param_call_readers[key].add(self.current)
        if key not in self.param_called:
            return PARAM_CALL_NONE
        return PARAM_CALL_MAY if key in self.param_uncall_exit else PARAM_CALL_DEF

    def record_param_call_summary(self, qual: str, may_called: Set[str], uncall_exits: Set[str]) -> None:
        for pname in may_called:
            self.pending_param_called.add((qual, pname))
        for pname in uncall_exits:
            self.pending_param_uncall_exit.add((qual, pname))

    def record_constructed(self, cid: str) -> None:
        if cid in self.constructed_classes:
            return
        for owner in self.program.all_mro_owners(cid):
            if owner in self.program.classes:
                self.constructed_classes.add(owner)

    def caller_can_supply(self, caller: Unit, scope_id: int) -> bool:
        mod_rel = self._module_scope_rel.get(scope_id)
        if mod_rel is not None:
            return caller.rel == mod_rel
        if isinstance(caller, FunctionInfo):
            return scope_id in self._func_ancestor_scopes[caller.qual]
        return self._scope_rel.get(scope_id) == caller.rel

    def _propagate_free_needs(self, start_qual: str, added: Set[Tuple[int, str]]) -> None:
        work: List[Tuple[str, Set[Tuple[int, str]]]] = [(start_qual, added)]
        while work:
            qual, incoming = work.pop()
            current = self.needed_free_vars[qual]
            diff = incoming - current
            if not diff:
                continue
            current.update(diff)
            for caller_uid in self.callers_of.get(qual, ()):
                caller = self.units[caller_uid]
                kept = {item for item in diff if self.caller_can_supply(caller, item[0])}
                if not kept:
                    continue
                if caller_uid in self._admitted:
                    self._enqueue(caller_uid)
                if isinstance(caller, FunctionInfo):
                    caller_scope_id = id(caller.node)
                    further = {item for item in kept if item[0] != caller_scope_id}
                    if further:
                        work.append((caller.qual, further))

    def mark_escaped(self, qual: str) -> None:
        """函数或 lambda 发生逃逸：唤醒它以读取逃逸闭包出口与默认实参。"""
        if qual in self.escaped_funcs:
            return
        self.escaped_funcs.add(qual)
        uid = self.unit_id_by_qual[qual]
        if uid in self._admitted:
            self._enqueue(uid)

    def _flush(self) -> None:
        for key, values in self.pending.items():
            old = self.values.get(key, EMPTY)
            if values <= old:
                continue
            new = normalize(old | values)
            if new != old:
                self.values[key] = new
                for unit in self.readers.get(key, ()):
                    self._enqueue(unit)
        self.pending = {}
        for key, items in self.pending_origins.items():
            old_o = self.origins.get(key, frozenset())
            if items <= old_o:
                continue
            new_o = old_o | items
            self.origins[key] = new_o
            for unit in self.readers.get(key, ()):
                self._enqueue(unit)
        self.pending_origins = {}
        for qual, updates in self.pending_nl_outs.items():
            cur_map = self.nl_outs.setdefault(qual, {})
            changed = False
            for nl_key, incoming in updates.items():
                old_nl = cur_map.get(nl_key)
                if old_nl is None:
                    cur_map[nl_key] = incoming
                    changed = True
                else:
                    merged_nl = NonlocalWrite(
                        normalize(old_nl.values | incoming.values),
                        old_nl.origins | incoming.origins,
                        old_nl.definite and incoming.definite,
                    )
                    if merged_nl != old_nl:
                        cur_map[nl_key] = merged_nl
                        changed = True
            if changed:
                for unit in self.nl_readers.get(qual, ()):
                    self._enqueue(unit)
        self.pending_nl_outs = {}
        changed_param_keys: Set[Tuple[str, str]] = set()
        for pkey in self.pending_param_called:
            if pkey not in self.param_called:
                self.param_called.add(pkey)
                changed_param_keys.add(pkey)
        self.pending_param_called.clear()
        for pkey in self.pending_param_uncall_exit:
            if pkey not in self.param_uncall_exit:
                self.param_uncall_exit.add(pkey)
                if pkey in self.param_called:
                    changed_param_keys.add(pkey)
        self.pending_param_uncall_exit.clear()
        for pkey in changed_param_keys:
            for unit in self.param_call_readers.get(pkey, ()):
                self._enqueue(unit)

    def _enqueue(self, unit: int) -> None:
        if unit not in self.queued:
            self.queued.add(unit)
            heappush(self.queue, unit)

    def _fn_mentioned_attrs(self, fn: FunctionInfo) -> FrozenSet[str]:
        cached = self._fn_attr_mentions_cache.get(fn.qual)
        if cached is not None:
            return cached
        names: Set[str] = set()
        for child in ast.walk(fn.node):
            if isinstance(child, ast.Attribute):
                names.add(child.attr)
            elif isinstance(child, ast.Name):
                names.add(child.id)
        result = frozenset(names)
        self._fn_attr_mentions_cache[fn.qual] = result
        return result

    def _seed_open_methods_by_waves(self, walker_type: Type[Walker], origin: Callable[[str], str]) -> None:
        """第二阶段按拓扑/外层优先逐波补播未获实参的开放方法 ``self``/``cls``，避免抢先污染下游方法。"""
        method_kinds = (METHOD, GETTER, CACHED_PROPERTY, SETTER, DELETER, CLASSMETHOD)
        while True:
            empty_methods: List[Tuple[int, FunctionInfo]] = []
            for uid in sorted(self._admitted):
                unit = self.units[uid]
                if not isinstance(unit, FunctionInfo):
                    continue
                if unit.owner is None or unit.kind not in method_kinds or unit.qual in self.seeded_self_quals:
                    continue
                sig = unit.signature
                assert sig is not None
                if not sig.positional:
                    continue
                if not self.values.get(param_key(unit.qual, sig.positional[0])):
                    empty_methods.append((uid, unit))
            if not empty_methods:
                return
            if len(empty_methods) == 1:
                wave = empty_methods
            else:
                empty_uids = {uid for uid, _fn in empty_methods}
                mentions_by_uid = {uid: self._fn_mentioned_attrs(fn) for uid, fn in empty_methods}
                mention_counts: Dict[str, int] = defaultdict(int)
                for mset in mentions_by_uid.values():
                    for name in mset:
                        mention_counts[name] += 1
                upstream_counts: Dict[int, int] = {}
                for uid, fn in empty_methods:
                    is_dunder = fn.name.startswith("__") and fn.name.endswith("__")
                    caller_hits = len(self.callers_of.get(fn.qual, set()) & empty_uids - {uid})
                    if is_dunder:
                        mention_hits = 0
                    else:
                        self_hit = 1 if fn.name in mentions_by_uid[uid] else 0
                        mention_hits = max(0, mention_counts.get(fn.name, 0) - self_hit)
                    upstream_counts[uid] = caller_hits + mention_hits
                min_up = min(upstream_counts.values())
                wave = [(uid, fn) for uid, fn in empty_methods if upstream_counts[uid] == min_up]
            for uid, fn in wave:
                assert fn.owner is not None and fn.signature is not None
                self.seeded_self_quals.add(fn.qual)
                first_param = fn.signature.positional[0]
                seed_val: Values = (
                    frozenset({ClassObj(fn.owner.cid)}) if fn.kind == CLASSMETHOD else frozenset({Inst(fn.owner.cid)})
                )
                self.write(param_key(fn.qual, first_param), seed_val)
                self._enqueue(uid)
            self._flush()
            self._drain(walker_type, origin)

    def _activate_open_dataclasses(self, walker_type: Type[Walker], origin: Callable[[str], str]) -> None:
        """对第一阶段与开放方法逐波补播后仍 0 次构造的开放 ``@dataclass`` 激活默认字段与默认工厂。"""
        admitted_rels = {self.units[uid].rel for uid in self._admitted if isinstance(self.units[uid], ModuleInfo)}
        mod_uid_by_rel = {
            unit.rel: uid
            for uid, unit in enumerate(self.units)
            if isinstance(unit, ModuleInfo) and uid in self._admitted
        }
        to_requeue: Set[int] = set()
        for cls in self.program.classes.values():
            if not cls.is_dataclass or cls.rel not in admitted_rels:
                continue
            if cls.cid in self.constructed_classes or cls.cid in self.open_dataclass_cids:
                continue
            if not any(spec.default_expr is not None or spec.factory_expr is not None for spec in cls.fields):
                continue
            self.open_dataclass_cids.add(cls.cid)
            mod_uid = mod_uid_by_rel.get(cls.rel)
            if mod_uid is not None:
                to_requeue.add(mod_uid)
        if to_requeue:
            for uid in sorted(to_requeue):
                self._enqueue(uid)
            self._drain(walker_type, origin)

    def solve(self, walker_type: Type[Walker], admit: Callable[[Unit], bool], origin: Callable[[str], str]) -> None:
        self.fallback_mutated_globals = False
        for unit_id, unit in enumerate(self.units):
            if admit(unit):
                self._admitted.add(unit_id)
                self._enqueue(unit_id)
        self._drain(walker_type, origin)
        self._seed_open_methods_by_waves(walker_type, origin)
        self._activate_open_dataclasses(walker_type, origin)
        if self.mutated_global_waiters:
            self.fallback_mutated_globals = True
            for uid in list(self.mutated_global_waiters):
                if uid in self._admitted:
                    self._enqueue(uid)
            self.mutated_global_waiters.clear()
            self._drain(walker_type, origin)

    def _drain(self, walker_type: Type[Walker], origin: Callable[[str], str]) -> None:
        while self.queue:
            unit_id = heappop(self.queue)
            self.queued.discard(unit_id)
            self.walks[unit_id] += 1
            unit = self.units[unit_id]
            if self.walks[unit_id] > MAX_WALKS_PER_UNIT:
                name = unit.rel if isinstance(unit, ModuleInfo) else unit.qual
                raise RuntimeError(f"类型传播没有收敛：{name} 已遍历 {MAX_WALKS_PER_UNIT} 次")
            self.current = unit_id
            walker = walker_type(self, unit, origin(unit.rel))
            walker.run()
            self._flush()
            self.refs[unit_id] = walker.refs
            self.unresolved[unit_id] = walker.unresolved

    def evidence(self) -> Tuple[List[Reference], List[AttributeSite]]:
        return (
            [reference for unit in self.refs.values() for reference in unit],
            [site for unit in self.unresolved.values() for site in unit],
        )

    def _seed(self) -> None:
        """注解、参数级与函数级 type comment 给出的初始类型（方法 self/cls 由第二阶段按需逐波补播）。"""
        program = self.program
        for function in program.functions.values():
            if function.kind == LAMBDA:
                continue
            signature = function.signature
            assert signature is not None
            outer = function.scope.parent
            assert outer is not None
            allow_fwd = function.module.has_future_annotations
            node = function.node
            assert isinstance(node, FUNCTION_NODES)
            # 嵌套函数在非 future annotations 模式下其即时注解在宿主执行到 def 语句时动态求值（见 stmts._function_def）
            if not function.has_enclosing_function or allow_fwd:
                args = function.args
                for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                    self._seed_arg(function, outer, arg, allow_fwd)
                if args.vararg is not None:
                    v_vals = self._arg_type(function, outer, args.vararg, allow_fwd)
                    if v_vals:
                        self._seed_value(param_key(function.qual, args.vararg.arg), frozenset({SeqT(v_vals)}))
                if args.kwarg is not None:
                    k_vals = self._arg_type(function, outer, args.kwarg, allow_fwd)
                    if k_vals:
                        self._seed_value(param_key(function.qual, args.kwarg.arg), frozenset({MapT(EMPTY, k_vals)}))
                self._seed_value(
                    return_key(function.qual),
                    annotation_values(
                        program, outer, function.module, node.returns, def_node=node, allow_forward=allow_fwd
                    ),
                )
            else:
                args = function.args
                for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                    if arg.type_comment:
                        self._seed_value(
                            param_key(function.qual, arg.arg),
                            type_comment_values(program, outer, function.module, arg.type_comment, def_node=node),
                        )
                if args.vararg is not None and args.vararg.type_comment:
                    v_vals = type_comment_values(
                        program, outer, function.module, args.vararg.type_comment, def_node=node
                    )
                    if v_vals:
                        self._seed_value(param_key(function.qual, args.vararg.arg), frozenset({SeqT(v_vals)}))
                if args.kwarg is not None and args.kwarg.type_comment:
                    k_vals = type_comment_values(
                        program, outer, function.module, args.kwarg.type_comment, def_node=node
                    )
                    if k_vals:
                        self._seed_value(param_key(function.qual, args.kwarg.arg), frozenset({MapT(EMPTY, k_vals)}))
            if node.type_comment:
                self._seed_type_comment(function, node.type_comment)

    def _arg_type(self, function: FunctionInfo, outer, arg, allow_fwd: bool) -> Values:
        vals = annotation_values(
            self.program, outer, function.module, arg.annotation, def_node=function.node, allow_forward=allow_fwd
        )
        if arg.type_comment:
            vals = join(
                vals,
                type_comment_values(self.program, outer, function.module, arg.type_comment, def_node=function.node),
            )
        return vals

    def _seed_arg(self, function: FunctionInfo, outer, arg, allow_fwd: bool) -> None:
        self._seed_value(param_key(function.qual, arg.arg), self._arg_type(function, outer, arg, allow_fwd))

    def _seed_type_comment(self, function: FunctionInfo, comment: str) -> None:
        signature = function.signature
        assert signature is not None
        outer = function.scope.parent
        assert outer is not None
        parsed = function_type_comment(comment)
        if parsed is None:
            return
        params: List[Tuple[str, str]] = [(name, "normal") for name in signature.positional]
        if function.owner is not None and function.kind != STATIC and params:
            params = params[1:]
        if signature.vararg is not None:
            params.append((signature.vararg, "vararg"))
        params.extend((name, "normal") for name in signature.kwonly)
        if signature.kwarg is not None:
            params.append((signature.kwarg, "kwarg"))
        for (name, role), annotation in zip(params, parsed.argtypes):
            vals = annotation_values(
                self.program, outer, function.module, annotation, def_node=function.node, allow_forward=True
            )
            if not vals:
                continue
            if role == "vararg":
                self._seed_value(param_key(function.qual, name), frozenset({SeqT(vals)}))
            elif role == "kwarg":
                self._seed_value(param_key(function.qual, name), frozenset({MapT(EMPTY, vals)}))
            else:
                self._seed_value(param_key(function.qual, name), vals)
        self._seed_value(
            return_key(function.qual),
            annotation_values(
                self.program, outer, function.module, parsed.returns, def_node=function.node, allow_forward=True
            ),
        )

    def _seed_value(self, key: Key, values: Values) -> None:
        if values:
            self.values[key] = join(self.values.get(key, EMPTY), values)
