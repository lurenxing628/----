"""单元遍历：按语句顺序给表达式求值，记下引用，并把类型写回传播状态。

- 模块顶层与函数局部按语句顺序强覆盖（分支、短路表达式与循环回边统一经 ``Snapshot`` 汇合）；
  模块结束写终态导出 ``export_global_key``，真调用仓内 callable 时按需投递活动自由变量值与来源，
  逃逸闭包按词法作用域 ``scope_id`` 统一读宿主出口（函数 / lambda / 推导式）；
- ``Walker.dicts`` 三表合一维护单元内局部可写字典的流敏感状态、逃逸增量同步与强/弱更新边界；
- 类成员读写、删除、``super()`` 与隐式协议统一经 ``Program.resolve_members`` / ``resolve_on_mro``
  服从各合法分支 MRO 首提供者，并合并沿途（含首提供者自身）动态类属性 ``class_attr_key``。
"""

from __future__ import annotations

import ast
from typing import Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from . import calls, exprs, stmts
from .ast_nodes import FUNCTION_NODES, LOCATED, node_span
from .binder import Binding
from .call_bind import bind_call_pack
from .frames import (
    DictState,
    Frame,
    FrameSnap,
    LoopExits,
    NonlocalWrite,
    Snapshot,
    SyncSlot,
    TryFinallyFrame,
    merge_dict_states,
    merge_nonlocal_maps,
    param_names,
)
from .imports import ModuleInfo
from .model import DELETE, LOAD, PROPERTY, PROTOCOL, REFERENCE, STORE, AttributeSite, Reference
from .program import (
    ATTR,
    BUILTIN_NAMES,
    CACHED_PROPERTY,
    CLASSMETHOD,
    EXTERNAL_MEMBER,
    GETTER,
    LAMBDA,
    METHOD,
    STATIC,
    ClassMember,
    FunctionInfo,
)
from .protocols import (
    COMPARE_OPERATORS,
    CONTAINER_PROTOCOLS,
    FORMAT,
    FORWARD,
    HASH,
    Chain,
    IteratorProtocol,
)
from .scope import CLASS, MODULE, Scope
from .solver import (
    Solver,
    Unit,
    class_attr_key,
    closure_exit_key,
    closure_exit_origin_key,
    default_val_key,
    dyn_field_key,
    export_global_key,
    export_origin_key,
    field_default_key,
    field_key,
    free_origin_key,
    free_var_key,
    param_key,
    return_key,
)
from .values import (
    EMPTY,
    KEYMAP_BOTTOM,
    NONE_VAL,
    ClassObj,
    ContainerMethod,
    DictView,
    ExternalRef,
    Func,
    Inst,
    KeyMap,
    LazyIter,
    ManySites,
    MapT,
    Method,
    ModuleRef,
    PartialV,
    SeqT,
    Site,
    SuperV,
    Tup,
    Value,
    Values,
    join,
    keymap_from_unknown,
    keymap_join,
    slot_present,
    with_members,
)

_DICT_METHODS = frozenset({"get", "pop", "setdefault", "update", "popitem", "clear", "copy", "keys", "values", "items"})
_LIST_METHODS = frozenset(
    {"append", "extend", "insert", "remove", "pop", "clear", "copy", "sort", "reverse", "count", "index"}
)
_SET_METHODS = frozenset(
    {
        "add",
        "update",
        "intersection_update",
        "difference_update",
        "symmetric_difference_update",
        "discard",
        "remove",
        "pop",
        "clear",
        "copy",
    }
)
_TUP_METHODS = frozenset({"count", "index"})
_ALL_CONTAINER_METHODS = _DICT_METHODS | _LIST_METHODS | _SET_METHODS | _TUP_METHODS
_MAY_RAISE_EXPRS = (
    ast.Call,
    ast.Subscript,
    ast.Attribute,
    ast.BinOp,
    ast.UnaryOp,
    ast.Compare,
    ast.Yield,
    ast.YieldFrom,
    ast.Await,
)


def _container_allows_method(value: Value, name: str) -> bool:
    if calls.is_dict_site(value) or isinstance(value, MapT):
        return name in _DICT_METHODS
    if isinstance(value, Site):
        return name in (_SET_METHODS if value.kind == "set" else _LIST_METHODS)
    if isinstance(value, SeqT):
        return name in _LIST_METHODS
    if isinstance(value, Tup):
        return name in _TUP_METHODS
    if isinstance(value, ManySites):
        return name in _ALL_CONTAINER_METHODS
    return False


class Walker:
    def __init__(self, solver: Solver, unit: Unit, origin: str) -> None:
        self.solver = solver
        self.origin = origin
        self.program = solver.program
        self.unit = unit
        self.module: ModuleInfo = unit if isinstance(unit, ModuleInfo) else unit.module
        self.rel = self.module.rel
        self.frames: List[Frame] = []
        self.refs: List[Reference] = []
        self.candidates = solver.candidates
        self.unresolved: List[AttributeSite] = []
        self.returns: List[Values] = []
        self.yields: List[Values] = []
        self.dicts: Dict[Site, DictState] = {}
        self.nl_writes: Dict[Tuple[int, str], NonlocalWrite] = {}
        self.nl_return_snaps: List[Dict[Tuple[int, str], NonlocalWrite]] = []
        self.var_sync_slots: Dict[str, Set[SyncSlot]] = {}
        self.inst_field_funcs: Dict[str, Set[str]] = {}
        self.local_created_classes: Set[str] = set()
        self.local_seq_elems: Dict[Site, Set[Value]] = {}
        self.def_called_params: FrozenSet[str] = frozenset()
        self.may_called_params: Set[str] = set()
        self.def_return_params: List[FrozenSet[str]] = []
        self.parents: List[ast.AST] = []
        self.statement_base = 0
        self.reachable = True
        self.loop_depth = 0
        self.loop_stack: List[LoopExits] = []
        self.finally_stack: List[TryFinallyFrame] = []
        self.except_acc_stack: List[Tuple[int, List[Snapshot]]] = []
        self.with_raise_acc_stack: List[Tuple[int, List[Snapshot]]] = []
        self._stmt_may_raise = False

    # --- 统一跨帧 + 字典 + nonlocal 控制流快照 ----------------------------------------------------------

    def snapshot(self, frame_depth: Optional[int] = None) -> Snapshot:
        frames = self.frames if frame_depth is None else self.frames[:frame_depth]
        return Snapshot(
            frames=tuple(
                FrameSnap(dict(f.names), dict(f.var_origins), frozenset(f.maybe_unbound), dict(f.param_aliases))
                for f in frames
            ),
            dicts=dict(self.dicts),
            nl_writes=dict(self.nl_writes),
            def_called_params=self.def_called_params,
        )

    def restore(self, snap: Snapshot) -> None:
        for frame, fsnap in zip(self.frames, snap.frames):
            frame.names = dict(fsnap.names)
            frame.var_origins = dict(fsnap.origins)
            frame.maybe_unbound = set(fsnap.maybe_unbound)
            frame.param_aliases = dict(fsnap.param_aliases)
        self.dicts = dict(snap.dicts)
        self.nl_writes = dict(snap.nl_writes)
        self.def_called_params = snap.def_called_params

    def record_except_point(self) -> None:
        if not self.except_acc_stack:
            return
        depth, acc = self.except_acc_stack[-1]
        snap = self.snapshot(depth)
        if acc[-1] != snap:
            acc.append(snap)

    def record_may_raise_point(self) -> None:
        if not self.with_raise_acc_stack:
            return
        self._stmt_may_raise = True

    def flush_may_raise_snapshot(self) -> None:
        if not self.with_raise_acc_stack:
            return
        depth, acc = self.with_raise_acc_stack[-1]
        snap = self.snapshot(depth)
        if not acc or acc[-1] != snap:
            acc.append(snap)

    def has_nonlocal_targets(self) -> bool:
        mutated = self.program.nonlocal_mutated_scopes
        if not mutated:
            return False
        return any(id(frame.scope.node) in mutated for frame in self.frames)

    def merge_snapshots(self, *snaps: Snapshot) -> Snapshot:
        if len(snaps) == 1:
            return snaps[0]
        first = snaps[0]
        if all(s is first for s in snaps[1:]):
            return first
        frame_count = len(first.frames)
        merged_frames: List[FrameSnap] = []
        for idx in range(frame_count):
            is_class = self.frames[idx].scope.kind == CLASS
            f0 = first.frames[idx]
            if not is_class and all(
                s.frames[idx].names == f0.names
                and s.frames[idx].origins == f0.origins
                and s.frames[idx].param_aliases == f0.param_aliases
                for s in snaps[1:]
            ):
                merged_frames.append(f0)
                continue
            merged_names: Dict[str, Values] = dict(f0.names)
            merged_origins: Dict[str, FrozenSet[str]] = dict(f0.origins)
            merged_aliases: Dict[str, FrozenSet[str]] = dict(f0.param_aliases)
            all_keys: Set[str] = set(f0.names.keys()) if is_class else set()
            for snap in snaps[1:]:
                fsnap = snap.frames[idx]
                if is_class:
                    all_keys.update(fsnap.names.keys())
                for name, values in fsnap.names.items():
                    prev = merged_names.get(name)
                    if prev is None:
                        merged_names[name] = values
                    elif prev is not values:
                        merged_names[name] = join(prev, values)
                for name, items in fsnap.origins.items():
                    prev_o = merged_origins.get(name)
                    if prev_o is None:
                        merged_origins[name] = items
                    elif prev_o is not items:
                        merged_origins[name] = prev_o | items
                for name, pset in fsnap.param_aliases.items():
                    prev_p = merged_aliases.get(name)
                    if prev_p is None:
                        merged_aliases[name] = pset
                    elif prev_p is not pset:
                        merged_aliases[name] = prev_p | pset
            maybe_unbound: Set[str] = set()
            if is_class:
                for key in all_keys:
                    if any(key not in s.frames[idx].names or key in s.frames[idx].maybe_unbound for s in snaps):
                        maybe_unbound.add(key)
            merged_frames.append(FrameSnap(merged_names, merged_origins, frozenset(maybe_unbound), merged_aliases))
        d0 = first.dicts
        if all(s.dicts == d0 for s in snaps[1:]):
            merged_dicts = dict(d0)
        else:
            merged_dicts = dict(d0)
            for snap in snaps[1:]:
                for site, state in snap.dicts.items():
                    prev_st = merged_dicts.get(site)
                    if prev_st is None:
                        merged_dicts[site] = state
                    elif prev_st is not state:
                        merged_dicts[site] = merge_dict_states(prev_st, state)
        nl0 = first.nl_writes
        if all(s.nl_writes == nl0 for s in snaps[1:]):
            merged_nl = dict(nl0)
        else:
            merged_nl = merge_nonlocal_maps([s.nl_writes for s in snaps])
        merged_def_params = first.def_called_params
        for snap in snaps[1:]:
            merged_def_params = merged_def_params & snap.def_called_params
        return Snapshot(tuple(merged_frames), merged_dicts, merged_nl, merged_def_params)

    def apply_merged(self, *snaps: Snapshot) -> None:
        self.restore(self.merge_snapshots(*snaps))

    # --- 单元执行入口 -----------------------------------------------------------------------------------

    def run(self) -> None:
        if isinstance(self.unit, ModuleInfo):
            frame = Frame(self.module.scope, "<module>")
            self.frames.append(frame)
            self.body(self.module.tree.body)
            for name, values in frame.names.items():
                calls.publish_dict_sites(self, values)
                self.solver.write(export_global_key(self.rel, name), values)
                # 顶层函数自身定义名不标逃逸；通过别的名字或容器对外导出的函数按逃逸处理
                self_qual = f"{self.rel}::{name}"
                non_self = frozenset(v for v in values if not (isinstance(v, Func) and v.qual == self_qual))
                if non_self:
                    self.mark_escaped_values(non_self)
            for name, origins in frame.var_origins.items():
                self.solver.write_origins(export_origin_key(self.rel, name), origins)
            return
        function = self.unit
        frame = Frame(function.scope, function.qual, function=function)
        self.frames.append(frame)
        self._init_function_params(function, frame)
        node = function.node
        if isinstance(node, ast.Lambda):
            self.parents.append(node)
            result = self.ev(node.body)
            self.parents.pop()
            if self.nl_writes:
                self.nl_return_snaps.append(dict(self.nl_writes))
            self.def_return_params.append(self.def_called_params)
        else:
            assert isinstance(node, FUNCTION_NODES)
            self.body(node.body)
            result = join(*self.returns)
            if function.is_generator:
                result = join(result, frozenset({SeqT(join(*self.yields))}))
            if self.reachable:
                self.nl_return_snaps.append(dict(self.nl_writes))
                self.def_return_params.append(self.def_called_params)
        calls.publish_dict_sites(self, result)
        self.mark_escaped_values(result)
        self.solver.write(return_key(function.qual), result)
        if self.reachable:
            self.write_closure_exit()
        if self.may_called_params or self.def_return_params:
            uncall_exits: Set[str] = set()
            if self.def_return_params:
                for pname in param_names(function):
                    if any(pname not in ret_set for ret_set in self.def_return_params):
                        uncall_exits.add(pname)
            self.solver.record_param_call_summary(function.qual, self.may_called_params, uncall_exits)
        if self.nl_return_snaps:
            merged_nl = merge_nonlocal_maps(self.nl_return_snaps)
            is_escaped = function.qual in self.solver.escaped_funcs
            for (scope_id, name), eff in merged_nl.items():
                calls.publish_dict_sites(self, eff.values)
                self.solver.write_nonlocal_out(function.qual, scope_id, name, eff)
                if is_escaped:
                    if eff.values:
                        self.solver.write(closure_exit_key(scope_id, name), eff.values)
                    if eff.origins:
                        self.solver.write_origins(closure_exit_origin_key(scope_id, name), eff.origins)

    def _init_function_params(self, function: FunctionInfo, frame: Frame) -> None:
        signature = function.signature
        assert signature is not None
        escaped = function.qual in self.solver.escaped_funcs
        kwarg_name = signature.kwarg
        for name in param_names(function):
            self.var_sync_slots.setdefault(name, set()).add(("param", function.qual, name))
            frame.param_aliases[name] = frozenset({name})
            if name == kwarg_name:
                continue
            vals = self.solver.read(param_key(function.qual, name))
            if escaped and name in signature.defaults:
                vals = join(vals, self.solver.read(default_val_key(function.qual, name)))
            frame.names[name] = vals
        if kwarg_name is not None:
            kw_site = Site(function.rel, function.node.lineno, function.node.col_offset, "kwargs")
            raw = self.solver.read(param_key(function.qual, kwarg_name))
            init_km = KEYMAP_BOTTOM
            for val in raw:
                if isinstance(val, KeyMap):
                    init_km = keymap_join(init_km, val)
                elif isinstance(val, MapT):
                    init_km = keymap_join(init_km, keymap_from_unknown(val.values))
            self.dicts[kw_site] = DictState(init_km)
            frame.names[kwarg_name] = frozenset({kw_site})

    def write_closure_exit(self, frame: Optional[Frame] = None) -> None:
        """函数 / lambda / 推导式退出时把当前活动局部绑定与来源写入 ``closure_exit_key``。"""
        target = self.frames[0] if frame is None else frame
        scope_id = id(target.scope.node)
        if scope_id in self.solver.closure_scope_ids:
            for name, values in target.names.items():
                calls.publish_dict_sites(self, values)
                self.solver.write(closure_exit_key(scope_id, name), values)
            for name, origins in target.var_origins.items():
                self.solver.write_origins(closure_exit_origin_key(scope_id, name), origins)

    def _read_nonlocal_for_forward(
        self, caller_qual: str, scope_id: int, name: str, *, include_exit: bool
    ) -> Tuple[Values, FrozenSet[str]]:
        vals = self.solver.read(free_var_key(caller_qual, scope_id, name))
        origs = self.solver.read_origins(free_origin_key(caller_qual, scope_id, name))
        if include_exit and caller_qual in self.solver.escaped_funcs:
            vals = join(vals, self.solver.read(closure_exit_key(scope_id, name)))
            origs = origs | self.solver.read_origins(closure_exit_origin_key(scope_id, name))
        return vals, origs

    def deliver_free_vars(self, callee: FunctionInfo) -> None:
        """真正进入仓内 callable 时，沿可达调用链按需投递当前活动自由变量值与来源。"""
        needed = self.solver.record_call_relation(self.solver.current, callee.qual)
        if not needed:
            return
        active_by_scope = {id(frame.scope.node): frame for frame in self.frames}
        caller_qual = self.unit.qual if isinstance(self.unit, FunctionInfo) else None
        for scope_id, name in needed:
            frame = active_by_scope.get(scope_id)
            if frame is not None:
                val = frame.names.get(name, EMPTY)
                if val:
                    calls.publish_dict_sites(self, val)
                    self.solver.write(free_var_key(callee.qual, scope_id, name), val)
                orig = frame.var_origins.get(name, frozenset())
                if orig:
                    self.solver.write_origins(free_origin_key(callee.qual, scope_id, name), orig)
                if frame.scope.kind == MODULE:
                    self.solver.delivered_global_funcs.add((callee.qual, scope_id, name))
            elif caller_qual is not None:
                can_supply = self.solver.caller_can_supply(self.unit, scope_id)
                if not can_supply and (scope_id, name) not in callee.free_vars:
                    continue
                forwarded, forwarded_orig = self._read_nonlocal_for_forward(
                    caller_qual, scope_id, name, include_exit=can_supply
                )
                if forwarded:
                    self.solver.write(free_var_key(callee.qual, scope_id, name), forwarded)
                if forwarded_orig:
                    self.solver.write_origins(free_origin_key(callee.qual, scope_id, name), forwarded_orig)
                if can_supply and scope_id in self.solver._module_scope_rel:
                    self.solver.delivered_global_funcs.add((callee.qual, scope_id, name))

    def has_capturing_closure(self, values: Values) -> bool:
        """快速判断值集是否携带需活动栈捕获投递的仓内闭包（避免对普通 DTO/self 注册 sync_slot 监听）。"""
        if not values:
            return False
        pending: List[Value] = list(values)
        seen: Set[Value] = set()
        while pending:
            val = pending.pop()
            if val in seen:
                continue
            seen.add(val)
            if isinstance(val, (Func, Method)):
                if self.solver.needed_free_vars[val.qual]:
                    return True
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
            elif isinstance(val, Tup):
                for item in val.items:
                    pending.extend(item)
            elif isinstance(val, SeqT):
                pending.extend(val.elems)
            elif isinstance(val, MapT):
                pending.extend(val.values)
            elif calls.is_dict_site(val):
                assert isinstance(val, Site)
                local_st = self.dicts.get(val)
                if local_st is not None:
                    pending.extend(local_st.mapping.all_values())
            elif isinstance(val, Site):
                local_elems = self.local_seq_elems.get(val)
                if local_elems:
                    pending.extend(local_elems)
            elif isinstance(val, Inst):
                if val.cls in self.inst_field_funcs:
                    return True
                for owner in self.program.all_mro_owners(val.cls):
                    if owner in self.solver.sync_fields_by_cls or self.solver.values.get(dyn_field_key(owner)):
                        return True
        return False

    def deliver_active_captures(self, values: Values) -> None:
        """将当前活动栈帧的捕获变量与来源直接投递给实参或字段中的仓内闭包（零跨域广播）。"""
        if not values:
            return
        quals: Set[str] = set()
        pending: List[Value] = list(values)
        seen_vals: Set[Value] = set()
        while pending:
            val = pending.pop()
            if val in seen_vals:
                continue
            seen_vals.add(val)
            if isinstance(val, (Func, Method)):
                quals.add(val.qual)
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
            elif isinstance(val, Tup):
                for item in val.items:
                    pending.extend(item)
            elif isinstance(val, SeqT):
                pending.extend(val.elems)
            elif isinstance(val, MapT):
                pending.extend(val.values)
            elif calls.is_dict_site(val):
                assert isinstance(val, Site)
                local_st = self.dicts.get(val)
                if local_st is not None:
                    pending.extend(local_st.mapping.all_values())
            elif isinstance(val, Site):
                local_elems = self.local_seq_elems.get(val)
                if local_elems:
                    pending.extend(local_elems)
            elif isinstance(val, Inst):
                stored = self.inst_field_funcs.get(val.cls)
                if stored:
                    quals.update(stored)
                for owner in self.program.all_mro_owners(val.cls):
                    for fname in self.solver.sync_fields_by_cls.get(owner, ()):
                        pending.extend(self.solver.values.get(field_key(owner, fname), EMPTY))
                    dyn_vals = self.solver.values.get(dyn_field_key(owner), EMPTY)
                    if dyn_vals:
                        pending.extend(dyn_vals)
        if not quals:
            return
        active_by_scope = {id(frame.scope.node): frame for frame in self.frames}
        caller_qual = self.unit.qual if isinstance(self.unit, FunctionInfo) else None
        for qual in quals:
            needs = self.solver.needed_free_vars[qual]
            if not needs:
                continue
            for scope_id, name in needs:
                frame = active_by_scope.get(scope_id)
                if frame is not None:
                    val = frame.names.get(name, EMPTY)
                    if val:
                        calls.publish_dict_sites(self, val)
                        self.solver.write(free_var_key(qual, scope_id, name), val)
                    orig = frame.var_origins.get(name, frozenset())
                    if orig:
                        self.solver.write_origins(free_origin_key(qual, scope_id, name), orig)
                    if frame.scope.kind == MODULE:
                        self.solver.delivered_global_funcs.add((qual, scope_id, name))
                elif caller_qual is not None and self.solver.caller_can_supply(self.unit, scope_id):
                    forwarded, forwarded_orig = self._read_nonlocal_for_forward(
                        caller_qual, scope_id, name, include_exit=True
                    )
                    if forwarded:
                        self.solver.write(free_var_key(qual, scope_id, name), forwarded)
                    if forwarded_orig:
                        self.solver.write_origins(free_origin_key(qual, scope_id, name), forwarded_orig)
                    if scope_id in self.solver._module_scope_rel:
                        self.solver.delivered_global_funcs.add((qual, scope_id, name))

    def expr_sync_slots(self, expr: ast.AST) -> Set[SyncSlot]:
        """提取表达式静态关联的当前函数形参槽或对象同步回调字段槽。"""
        if isinstance(expr, ast.Name):
            return set(self.var_sync_slots.get(expr.id, ()))
        if isinstance(expr, ast.Subscript):
            return self.expr_sync_slots(expr.value)
        if isinstance(expr, ast.Attribute):
            slots: Set[SyncSlot] = set()
            if isinstance(expr.value, ast.Name):
                for frame in reversed(self.frames):
                    if expr.value.id in frame.names:
                        for val in frame.names[expr.value.id]:
                            if isinstance(val, Inst):
                                members = self.program.resolve_members(val.cls, expr.attr)
                                if not members or not all(m.kind in (METHOD, STATIC, CLASSMETHOD) for m in members):
                                    for owner in self.program.all_mro_owners(val.cls):
                                        if owner in self.program.classes:
                                            slots.add(("field", owner, expr.attr))
                                    slots.update(self.expr_sync_slots(expr.value))
                        break
            return slots
        if isinstance(expr, ast.IfExp):
            return self.expr_sync_slots(expr.body) | self.expr_sync_slots(expr.orelse)
        if isinstance(expr, ast.NamedExpr):
            return self.expr_sync_slots(expr.value)
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Attribute) and expr.func.attr == "get":
                return self.expr_sync_slots(expr.func.value)
            if expr.args:
                return self.expr_sync_slots(expr.args[0])
        return set()

    def propagate_sync_slots(self, target: ast.AST, slots: Set[SyncSlot]) -> None:
        if not slots:
            return
        if isinstance(target, ast.Name):
            self.var_sync_slots.setdefault(target.id, set()).update(slots)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                self.propagate_sync_slots(elt, slots)
        elif isinstance(target, ast.Starred):
            self.propagate_sync_slots(target.value, slots)

    def expr_param_aliases(self, expr: ast.AST) -> FrozenSet[str]:
        """提取表达式在当前函数作用域指向的未重绑原始形参名集合。"""
        if not isinstance(self.unit, FunctionInfo) or not self.frames:
            return frozenset()
        root = self.frames[0]
        if isinstance(expr, ast.Name):
            if self.frame.scope.binding_scope(expr.id) is root.scope:
                return root.param_aliases.get(expr.id, frozenset())
            return frozenset()
        if isinstance(expr, ast.IfExp):
            return self.expr_param_aliases(expr.body) | self.expr_param_aliases(expr.orelse)
        if isinstance(expr, ast.NamedExpr):
            return self.expr_param_aliases(expr.value)
        return frozenset()

    @property
    def frame(self) -> Frame:
        return self.frames[-1]

    def body(self, nodes: Sequence[ast.stmt]) -> None:
        for node in nodes:
            if not self.reachable:
                break
            if self.except_acc_stack:
                self.record_except_point()
            saved_raise = self._stmt_may_raise
            self._stmt_may_raise = False
            pre_with_snap = self.snapshot(self.with_raise_acc_stack[-1][0]) if self.with_raise_acc_stack else None
            self.stmt(node)
            if self.with_raise_acc_stack and self._stmt_may_raise:
                depth, acc = self.with_raise_acc_stack[-1]
                if pre_with_snap is not None and (not acc or acc[-1] != pre_with_snap):
                    acc.append(pre_with_snap)
                if self.reachable:
                    post_snap = self.snapshot(depth)
                    if not acc or acc[-1] != post_snap:
                        acc.append(post_snap)
            self._stmt_may_raise = saved_raise or self._stmt_may_raise
            if self.except_acc_stack and self.reachable:
                self.record_except_point()

    def stmt(self, node: ast.stmt) -> None:
        saved = self.statement_base
        self.statement_base = len(self.parents)
        self.parents.append(node)
        handler = stmts.STATEMENTS.get(type(node))
        if handler is not None:
            handler(self, node)
        else:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.expr):
                    self.ev(child)
        self.parents.pop()
        self.statement_base = saved

    def ev(self, node: ast.AST, callee: bool = False) -> Values:
        if self.with_raise_acc_stack and isinstance(node, _MAY_RAISE_EXPRS):
            self._stmt_may_raise = True
        self.parents.append(node)
        handler = exprs.EXPRESSIONS.get(type(node))
        if handler is not None:
            result = handler(self, node, callee)
        else:
            for child in ast.iter_child_nodes(node):
                self.ev(child)
            result = EMPTY
        self.parents.pop()
        return result

    def _class_frame_name(self, frame: Frame, name: str) -> Tuple[Values, FrozenSet[str]]:
        """类体运行期 ``LOAD_NAME``：确定已绑定取类局部；未绑定/可能未绑定回退模块作用域与内置（跳过外层函数）。"""
        in_frame = name in frame.names
        if in_frame and name not in frame.maybe_unbound:
            return frame.names[name], frame.var_origins.get(name, frozenset())
        mod_scope = self.module.scope
        if mod_scope.binding_scope(name) is mod_scope:
            fb_vals = self._scope_values(mod_scope, name)
            fb_orig = self._scope_origins(mod_scope, name)
        else:
            fb_vals = (
                frozenset({ExternalRef(self.program.index.externals.builtin(name))}) if name in BUILTIN_NAMES else EMPTY
            )
            fb_orig = frozenset()
        if not in_frame:
            return fb_vals, fb_orig
        return join(frame.names[name], fb_vals), frame.var_origins.get(name, frozenset()) | fb_orig

    def load_name(self, name: str, node: ast.Name, callee: bool) -> Values:
        scope = self.frame.scope.binding_scope(name)
        if scope is None:
            return (
                frozenset({ExternalRef(self.program.index.externals.builtin(name))}) if name in BUILTIN_NAMES else EMPTY
            )
        if scope is self.frame.scope and scope.kind == CLASS:
            values, origins = self._class_frame_name(self.frame, name)
        else:
            origins = self._scope_origins(scope, name)
            values = self._scope_values(scope, name)
        for target in origins:
            o_rel, _, o_name = target.partition("::")
            self._record_variable(o_rel, o_name, LOAD, node)
        if not callee:
            self.record_reference(values, node)
        return values

    def _should_read_mutated_global_export(self, qual: str, scope_id: int, name: str) -> bool:
        if qual in self.solver.escaped_funcs or qual in self.solver.cross_module_called:
            return True
        if (qual, scope_id, name) in self.solver.delivered_global_funcs:
            return False
        if self.solver.fallback_mutated_globals:
            return True
        self.solver.mutated_global_waiters.add(self.solver.current)
        return False

    def _scope_values(self, scope: Scope, name: str) -> Values:
        for frame in reversed(self.frames):
            if frame.scope is scope:
                return frame.names.get(name, EMPTY)
        assert isinstance(self.unit, FunctionInfo)
        scope_id = id(scope.node)
        if scope.kind == MODULE:
            if name in self.module.mutated_globals:
                delivered = self.solver.read(free_var_key(self.unit.qual, scope_id, name))
                if self._should_read_mutated_global_export(self.unit.qual, scope_id, name):
                    return join(self.solver.read(export_global_key(self.rel, name)), delivered)
                return delivered
            return self.solver.read(export_global_key(self.rel, name))
        nl_eff = self.nl_writes.get((scope_id, name))
        if nl_eff is not None and nl_eff.definite:
            return nl_eff.values
        found = self.solver.read(free_var_key(self.unit.qual, scope_id, name))
        if self.unit.qual in self.solver.escaped_funcs:
            found = join(found, self.solver.read(closure_exit_key(scope_id, name)))
        return join(found, nl_eff.values) if nl_eff is not None else found

    def _scope_origins(self, scope: Scope, name: str) -> FrozenSet[str]:
        for frame in reversed(self.frames):
            if frame.scope is scope:
                return frame.var_origins.get(name, frozenset())
        assert isinstance(self.unit, FunctionInfo)
        scope_id = id(scope.node)
        if scope.kind == MODULE:
            if name in self.module.mutated_globals:
                delivered = self.solver.read_origins(free_origin_key(self.unit.qual, scope_id, name))
                if self._should_read_mutated_global_export(self.unit.qual, scope_id, name):
                    return self.solver.read_origins(export_origin_key(self.rel, name)) | delivered
                return delivered
            return self.solver.read_origins(export_origin_key(self.rel, name))
        nl_eff = self.nl_writes.get((scope_id, name))
        if nl_eff is not None and nl_eff.definite:
            return nl_eff.origins
        found = self.solver.read_origins(free_origin_key(self.unit.qual, scope_id, name))
        if self.unit.qual in self.solver.escaped_funcs:
            found = found | self.solver.read_origins(closure_exit_origin_key(scope_id, name))
        return found | nl_eff.origins if nl_eff is not None else found

    def bind_name(
        self,
        name: str,
        values: Values,
        node: ast.AST,
        *,
        var_origins: Optional[FrozenSet[str]] = None,
        param_aliases: Optional[FrozenSet[str]] = None,
    ) -> None:
        scope = self.frame.scope.binding_scope(name)
        assert scope is not None
        if scope.kind == MODULE:
            self.record_variable_write(self.module, name, STORE, node)
            if var_origins is None:
                is_var_write = name in self.module.var_names and not isinstance(
                    node, (*FUNCTION_NODES, ast.ClassDef, ast.Import, ast.ImportFrom)
                )
                origins: FrozenSet[str] = frozenset({f"{self.rel}::{name}"}) if is_var_write else frozenset()
            else:
                origins = var_origins
            if not (isinstance(self.unit, ModuleInfo) and self.frames[0].scope is scope):
                calls.publish_dict_sites(self, values)
                self.mark_escaped_values(values)
                self.solver.write(export_global_key(self.rel, name), values)
                self.solver.write_origins(export_origin_key(self.rel, name), origins)
            for frame in reversed(self.frames):
                if frame.scope is scope:
                    frame.names[name] = values
                    frame.maybe_unbound.discard(name)
                    if origins:
                        frame.var_origins[name] = origins
                    else:
                        frame.var_origins.pop(name, None)
                    return
            return
        for frame in reversed(self.frames):
            if frame.scope is scope:
                frame.names[name] = values
                frame.maybe_unbound.discard(name)
                if var_origins:
                    frame.var_origins[name] = var_origins
                else:
                    frame.var_origins.pop(name, None)
                if param_aliases:
                    frame.param_aliases[name] = param_aliases
                else:
                    frame.param_aliases.pop(name, None)
                return
        if scope.kind != CLASS:
            scope_id = id(scope.node)
            calls.publish_dict_sites(self, values)
            self.nl_writes[(scope_id, name)] = NonlocalWrite(values, var_origins or frozenset(), definite=True)

    def delete_name(self, name: str, node: ast.Name) -> None:
        scope = self.frame.scope.binding_scope(name)
        if scope is not None and scope.kind == MODULE:
            self.record_variable_write(self.module, name, DELETE, node)
        if scope is self.frame.scope:
            self.frame.names.pop(name, None)
            self.frame.var_origins.pop(name, None)
            self.frame.param_aliases.pop(name, None)
            self.frame.maybe_unbound.discard(name)
        elif scope is not None and scope.kind not in (MODULE, CLASS):
            for frame in reversed(self.frames):
                if frame.scope is scope:
                    frame.names.pop(name, None)
                    frame.var_origins.pop(name, None)
                    frame.param_aliases.pop(name, None)
                    return
            self.nl_writes[(id(scope.node), name)] = NonlocalWrite(EMPTY, frozenset(), definite=True)

    def method_frame(self) -> Optional[Frame]:
        for frame in reversed(self.frames):
            if frame.function is not None and frame.function.owner is not None:
                return frame
        return None

    # --- 唯一类成员命名空间读写删 -----------------------------------------------------------------------

    def attribute_load(self, receivers: Values, name: str, node: ast.AST, callee: bool) -> Values:
        found: List[Values] = []
        tracked = with_members(receivers)
        resolved = bool(tracked)
        only_recv = len(receivers) == 1
        for receiver in tracked:
            if _container_allows_method(receiver, name):
                values: Optional[Values] = frozenset({ContainerMethod(name, frozenset({receiver}), only_recv)})
            elif isinstance(receiver, Inst):
                values = self._instance_attribute(receiver, name, node)
            elif isinstance(receiver, ClassObj):
                values = self._class_attribute(receiver, name)
            elif isinstance(receiver, ModuleRef):
                values = self.module_attribute(receiver.name, name, node)
            elif isinstance(receiver, ExternalRef):
                symbol = self.program.index.externals.attribute(receiver.name, name)
                values = None if symbol is None else frozenset({ExternalRef(symbol)})
            elif isinstance(receiver, SuperV):
                values = self._super_attribute(receiver, name, node)
            else:
                values = None
            if values is None:
                resolved = False
            else:
                found.append(values)
        if not resolved and self.candidates is None:
            self.unresolved.append(self.attribute_site(name, node))
        result = join(*found)
        if not callee:
            self.record_reference(result, node)
        return result

    def _dynamic_class_attrs_on_mro(self, owners: Sequence[str], name: str, stop_at: Optional[str]) -> List[Values]:
        """沿单条 MRO 收集直到并包含 ``stop_at``（静态首提供者）为止的动态 ``class_attr_key`` 写入。"""
        found: List[Values] = []
        for owner in owners:
            if owner in self.program.classes:
                found.append(self.solver.read(class_attr_key(owner, name)))
            if owner == stop_at:
                break
        return found

    def _instance_attribute(self, receiver: Inst, name: str, node: ast.AST) -> Optional[Values]:
        program = self.program
        found: List[Values] = []
        any_resolved = False
        for mro in program.classes[receiver.cls].mros:
            members = program.resolve_on_mro(mro, name)
            stop_owner = members[0].owner if members else None
            if members and all(m.kind == GETTER for m in members):
                any_resolved = True
                found.extend(self._dynamic_class_attrs_on_mro(mro, name, stop_owner))
                for member in members:
                    if member.getter is not None:
                        found.append(self.call_member(PROPERTY, member.getter, receiver, node))
                continue
            explicit_found = [self.solver.read(field_key(owner, name)) for owner in mro if owner in program.classes]
            explicit_found.extend(self._dynamic_class_attrs_on_mro(mro, name, stop_owner))
            dyn_found = [self.solver.read(dyn_field_key(owner)) for owner in mro if owner in program.classes]
            branch_found = explicit_found + dyn_found
            if members:
                if any(m.kind == EXTERNAL_MEMBER for m in members) and len(members) == 1:
                    if any(explicit_found):
                        any_resolved = True
                        found.extend(branch_found)
                    else:
                        if any(dyn_found):
                            any_resolved = True
                            found.extend(dyn_found)
                        fb = self._fallback_getattr(receiver, name, node)
                        if fb is not None:
                            any_resolved = True
                            found.append(fb)
                    continue
                any_resolved = True
                for member in members:
                    if member.kind in (GETTER, CACHED_PROPERTY):
                        if member.getter is not None:
                            branch_found.append(self.call_member(PROPERTY, member.getter, receiver, node))
                    elif member.kind in (METHOD, STATIC, CLASSMETHOD):
                        branch_found.append(self._bind_member_value(member, receiver))
                found.extend(branch_found)
            elif any(explicit_found):
                any_resolved = True
                found.extend(branch_found)
            else:
                if any(dyn_found):
                    any_resolved = True
                    found.extend(dyn_found)
                # 单靠 dyn_field 非空绝不阻止同时尝试 __getattr__ 回退
                fb = self._fallback_getattr(receiver, name, node)
                if fb is not None:
                    any_resolved = True
                    found.append(fb)
        return join(*found) if any_resolved else None

    def _fallback_getattr(self, receiver: Inst, name: str, node: ast.AST) -> Optional[Values]:
        if name.startswith("__"):
            return None
        getters = [
            m
            for m in self.program.resolve_members(receiver.cls, "__getattr__")
            if m.kind in (METHOD, STATIC, CLASSMETHOD)
        ]
        if not getters:
            return None
        return join(*(self.invoke_member(PROTOCOL, g, receiver, node, detail="__getattr__") for g in getters))

    def _class_attribute(self, receiver: ClassObj, name: str) -> Optional[Values]:
        program = self.program
        found: List[Values] = []
        any_resolved = False
        for mro in program.classes[receiver.cls].mros:
            members = program.resolve_on_mro(mro, name)
            stop_owner = members[0].owner if members else None
            branch_found = self._dynamic_class_attrs_on_mro(mro, name, stop_owner)
            if members:
                if len(members) == 1 and members[0].kind == EXTERNAL_MEMBER:
                    symbol = program.index.externals.attribute(members[0].owner, name)
                    if symbol is not None:
                        branch_found.append(frozenset({ExternalRef(symbol)}))
                    if any(branch_found):
                        any_resolved = True
                        found.extend(branch_found)
                    continue
                any_resolved = True
                for member in members:
                    if member.kind in (METHOD, STATIC, CLASSMETHOD):
                        branch_found.append(self._bind_member_value(member, receiver))
                    elif member.kind == ATTR:
                        owner_cls = program.classes.get(member.owner)
                        if (
                            owner_cls is not None
                            and owner_cls.is_dataclass
                            and name not in owner_cls.removed_field_attrs
                        ):
                            branch_found.append(self.solver.read(field_default_key(member.owner, name)))
                    elif member.kind == EXTERNAL_MEMBER:
                        symbol = program.index.externals.attribute(member.owner, name)
                        if symbol is not None:
                            branch_found.append(frozenset({ExternalRef(symbol)}))
                found.extend(branch_found)
            elif any(branch_found):
                any_resolved = True
                found.extend(branch_found)
        return join(*found) if any_resolved else None

    def _super_attribute(self, receiver: SuperV, name: str, node: ast.AST) -> Values:
        found: List[Values] = []
        for value in receiver.receivers:
            if not isinstance(value, (Inst, ClassObj)):
                continue
            for mro in self.program.classes[value.cls].mros:
                if receiver.owner not in mro:
                    continue
                tail = mro[mro.index(receiver.owner) + 1 :]
                members = self.program.resolve_on_mro(tail, name)
                stop_owner = members[0].owner if members else None
                found.extend(self._dynamic_class_attrs_on_mro(tail, name, stop_owner))
                for member in members:
                    if member.kind in (GETTER, CACHED_PROPERTY):
                        if isinstance(value, Inst) and member.getter is not None:
                            found.append(self.call_member(PROPERTY, member.getter, value, node))
                    elif member.kind in (METHOD, STATIC, CLASSMETHOD):
                        found.append(self._bind_member_value(member, value))
        return join(*found)

    def _bind_member_value(self, member: ClassMember, receiver: Value) -> Values:
        function = member.function
        assert function is not None
        if member.kind == STATIC:
            return frozenset({Func(function.qual)})
        if member.kind == CLASSMETHOD:
            assert isinstance(receiver, (Inst, ClassObj))
            return frozenset({Method(function.qual, ClassObj(receiver.cls))})
        if isinstance(receiver, ClassObj):
            return frozenset({Func(function.qual)})
        return frozenset({Method(function.qual, receiver)})

    def module_export_values_and_origins(self, info: ModuleInfo, name: str) -> Tuple[Values, FrozenSet[str]]:
        """仓内模块运行时导出值与变量来源的唯一读取原语（``from m import x`` 与 ``m.x`` 共用）。"""
        vals = self.solver.read(export_global_key(info.rel, name))
        origins = self.solver.read_origins(export_origin_key(info.rel, name))
        if name in info.var_names:
            origins = origins | frozenset({f"{info.rel}::{name}"})
        return vals, origins

    def module_attribute(self, module_name: str, name: str, node: ast.AST) -> Values:
        index = self.program.index
        info = index.by_name.get(module_name)
        if info is not None and (name in info.top_bindings or not index.is_module(f"{module_name}.{name}")):
            vals, origins = self.module_export_values_and_origins(info, name)
            for target in origins:
                o_rel, _, o_name = target.partition("::")
                self._record_variable(o_rel, o_name, LOAD, node)
            return vals
        symbols = index.module_symbols(module_name, name)
        return self.program.symbol_values(symbols)

    def _param_inst_values(self) -> Set[Value]:
        param_insts: Set[Value] = set()
        if isinstance(self.unit, FunctionInfo) and self.frames:
            sig = self.unit.signature
            if sig is not None:
                for p in param_names(self.unit):
                    param_insts.update(self.frames[0].names.get(p, EMPTY))
        return param_insts

    def attribute_store(
        self,
        receivers: Values,
        name: str,
        values: Values,
        node: ast.AST,
        *,
        value_sync_slots: Optional[Set[SyncSlot]] = None,
    ) -> None:
        calls.publish_dict_sites(self, values)
        param_insts = self._param_inst_values()
        for receiver in receivers:
            if isinstance(receiver, Inst):
                for owner in self.program.all_mro_owners(receiver.cls):
                    if owner in self.program.classes and value_sync_slots:
                        fslot: SyncSlot = ("field", owner, name)
                        for src_slot in value_sync_slots:
                            self.solver.link_sync_slot(src_slot, fslot)
                if receiver in param_insts or receiver.cls not in self.local_created_classes:
                    self.mark_escaped_values(values)
                else:
                    stored = self._collect_func_quals(values)
                    if stored:
                        self.inst_field_funcs.setdefault(receiver.cls, set()).update(stored)
                members = self.program.resolve_members(receiver.cls, name)
                setters = [m for m in members if m.kind == GETTER]
                if setters:
                    for member in setters:
                        if member.setter is not None:
                            self.call_member(PROPERTY, member.setter, receiver, node, (values,))
                    if len(setters) == len(members):
                        continue
                self.solver.write(field_key(receiver.cls, name), values)
            elif isinstance(receiver, ClassObj):
                self.mark_escaped_values(values)
                self.solver.write(class_attr_key(receiver.cls, name), values)
            elif isinstance(receiver, ModuleRef):
                self.mark_escaped_values(values)
                info = self.program.index.by_name.get(receiver.name)
                if info is not None:
                    self.record_variable_write(info, name, STORE, node)
                    self.solver.write(export_global_key(info.rel, name), values)
        calls.external_slot_store(self, receivers, name, values, node)

    def dynamic_attribute_store(
        self,
        receivers: Values,
        values: Values,
        node: ast.AST,
        *,
        value_sync_slots: Optional[Set[SyncSlot]] = None,
    ) -> None:
        """动态属性名 ``setattr(obj, key, val)`` 写入：落入 ``dyn_field_key`` 并按目标生命周期处理闭包逃逸。"""
        calls.publish_dict_sites(self, values)
        if not receivers:
            self.mark_escaped_values(values)
            return
        param_insts = self._param_inst_values()
        for receiver in receivers:
            if isinstance(receiver, Inst):
                self.solver.write(dyn_field_key(receiver.cls), values)
                if receiver in param_insts or receiver.cls not in self.local_created_classes:
                    self.mark_escaped_values(values)
                else:
                    stored = self._collect_func_quals(values)
                    if stored:
                        self.inst_field_funcs.setdefault(receiver.cls, set()).update(stored)
            else:
                self.mark_escaped_values(values)

    def attribute_delete(self, receivers: Values, name: str, node: ast.AST) -> None:
        for receiver in receivers:
            if isinstance(receiver, Inst):
                for member in self.program.resolve_members(receiver.cls, name):
                    if member.kind == GETTER and member.deleter is not None:
                        self.call_member(PROPERTY, member.deleter, receiver, node)

    def attribute_site(self, name: str, node: ast.AST) -> AttributeSite:
        assert isinstance(node, LOCATED)
        return AttributeSite(name, self.rel, node.lineno, node.col_offset, self.frame.source_qual, self.origin)

    def bind(
        self,
        target: ast.AST,
        values: Values,
        *,
        value_sync_slots: Optional[Set[SyncSlot]] = None,
        value_param_aliases: Optional[FrozenSet[str]] = None,
    ) -> None:
        self.parents.append(target)
        if isinstance(target, ast.Name):
            self.bind_name(target.id, values, target, param_aliases=value_param_aliases)
            if value_sync_slots:
                self.var_sync_slots.setdefault(target.id, set()).update(value_sync_slots)
        elif isinstance(target, (ast.Tuple, ast.List)):
            self.record_may_raise_point()
            self._unpack(target.elts, values, target, value_sync_slots=value_sync_slots)
        elif isinstance(target, ast.Starred):
            self.bind(target.value, values, value_sync_slots=value_sync_slots)
        elif isinstance(target, ast.Attribute):
            self.record_may_raise_point()
            self.attribute_store(self.ev(target.value), target.attr, values, target, value_sync_slots=value_sync_slots)
        elif isinstance(target, ast.Subscript):
            self.record_may_raise_point()
            calls.subscript_store(self, self.ev(target.value), target, values)
        self.parents.pop()

    def _unpack(
        self,
        targets: Sequence[ast.expr],
        values: Values,
        node: ast.AST,
        *,
        value_sync_slots: Optional[Set[SyncSlot]] = None,
    ) -> None:
        star = next((index for index, target in enumerate(targets) if isinstance(target, ast.Starred)), None)
        slots: List[List[Values]] = [[] for _ in targets]
        for value in values:
            if isinstance(value, Tup) and star is None and len(value.items) == len(targets):
                for index, item in enumerate(value.items):
                    slots[index].append(item)
            elif isinstance(value, Tup) and star is not None and len(value.items) >= len(targets) - 1:
                tail = len(targets) - star - 1
                for index in range(star):
                    slots[index].append(value.items[index])
                slots[star].append(frozenset({SeqT(join(*value.items[star : len(value.items) - tail]))}))
                for offset in range(tail):
                    slots[star + 1 + offset].append(value.items[len(value.items) - tail + offset])
            else:
                elements = self.iterate(frozenset({value}), node)
                for index in range(len(targets)):
                    slots[index].append(frozenset({SeqT(elements)}) if index == star else elements)
        for target, parts in zip(targets, slots):
            self.bind(target, join(*parts), value_sync_slots=value_sync_slots)

    def record(
        self, kind: str, target: str, node: ast.AST, *, binding: Optional[Binding] = None, detail: str = ""
    ) -> None:
        if self.candidates is not None and target not in self.candidates:
            return
        line, col, end_line, end_col = node_span(node)
        self.refs.append(
            Reference(
                target,
                self.rel,
                line,
                col,
                end_line,
                end_col,
                self.frame.source_qual,
                kind,
                detail,
                self.origin,
                binding,
            )
        )

    def record_reference(self, values: Values, node: ast.AST) -> None:
        """记录非直接调用的函数引用证据（不触发闭包逃逸）。"""
        for value in values:
            if isinstance(value, (Func, Method)):
                if self.program.by_qual[value.qual].kind != LAMBDA:
                    self.record(REFERENCE, value.qual, node)

    def _collect_escaped_callables(self, values: Values) -> Tuple[Set[str], List[Method]]:
        quals: Set[str] = set()
        methods: List[Method] = []
        pending: List[Value] = list(values)
        seen: Set[Value] = set()
        while pending:
            val = pending.pop()
            if val in seen:
                continue
            seen.add(val)
            if isinstance(val, Func):
                quals.add(val.qual)
            elif isinstance(val, Method):
                quals.add(val.qual)
                methods.append(val)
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
            elif isinstance(val, Tup):
                for item in val.items:
                    pending.extend(item)
            elif isinstance(val, SeqT):
                pending.extend(val.elems)
            elif isinstance(val, MapT):
                pending.extend(val.keys)
                pending.extend(val.values)
            elif isinstance(val, KeyMap):
                pending.extend(val.all_values())
            elif calls.is_dict_site(val):
                assert isinstance(val, Site)
                local_st = self.dicts.get(val)
                if local_st is not None:
                    pending.extend(local_st.mapping.all_values())
                    pending.extend(local_st.keys)
            elif isinstance(val, Site):
                local_elems = self.local_seq_elems.get(val)
                if local_elems:
                    pending.extend(local_elems)
            elif isinstance(val, Inst):
                stored = self.inst_field_funcs.get(val.cls)
                if stored:
                    quals.update(stored)
        return quals, methods

    def _collect_func_quals(self, values: Values) -> Set[str]:
        quals, _methods = self._collect_escaped_callables(values)
        return quals

    def mark_escaped_values(self, values: Values) -> None:
        """函数值真实离开当前单元/传给不可控外部边界时标记闭包逃逸，并向逃逸绑定方法投递其 receiver。"""
        if not values:
            return
        quals, methods = self._collect_escaped_callables(values)
        for qual in quals:
            self.solver.mark_escaped(qual)
        for bound_method in methods:
            fn = self.program.by_qual[bound_method.qual]
            sig = fn.signature
            if sig is not None and sig.positional and fn.kind != STATIC:
                self.solver.write(param_key(fn.qual, sig.positional[0]), frozenset({bound_method.receiver}))

    def record_variable_write(self, module: ModuleInfo, name: str, kind: str, node: ast.AST) -> None:
        if name in module.var_names:
            self._record_variable(module.rel, name, kind, node)

    def _record_variable(self, rel: str, name: str, kind: str, node: ast.AST) -> None:
        target = f"{rel}::{name}"
        if self.candidates is not None and target not in self.candidates:
            return
        line, col, end_line, end_col = node_span(node)
        context = tuple(reversed(self.parents[self.statement_base : -1]))
        self.refs.append(
            Reference(
                target,
                self.rel,
                line,
                col,
                end_line,
                end_col,
                self.frame.source_qual,
                kind,
                "",
                self.origin,
                None,
                context,
            )
        )

    # --- 成员调用、协议、运算与迭代 ---------------------------------------------------------------------

    def call_member(
        self,
        kind: str,
        function: FunctionInfo,
        receiver: Optional[Value],
        node: ast.AST,
        operands: Sequence[Values] = (),
        detail: str = "",
    ) -> Values:
        """隐式调用成员（协议、property getter/setter/deleter、回调、__post_init__）。"""
        pack = calls.library_pack(operands)
        assert function.signature is not None
        recv_slot = slot_present(frozenset({receiver})) if receiver is not None else None
        bound = bind_call_pack(function.signature, pack, receiver=recv_slot)
        self.record(kind, function.qual, node, detail=detail)
        self.deliver_free_vars(function)
        calls.pass_arguments(self, function, bound)
        return self.solver.read(return_key(function.qual))

    def invoke_member(
        self,
        kind: str,
        member: ClassMember,
        receiver: Value,
        node: ast.AST,
        operands: Sequence[Values] = (),
        detail: str = "",
    ) -> Values:
        """按成员描述符绑定策略调用首提供者（统一委托 ``calls.invoke_member``）。"""
        return calls.invoke_member(self, member, receiver, node, calls.library_pack(operands), kind, detail=detail)

    def protocol(self, values: Values, chain: Chain, node: ast.AST, operands: Sequence[Values] = ()) -> Values:
        if not values:
            return EMPTY
        found = []
        is_format = chain == FORMAT
        for value in values:
            if not isinstance(value, Inst):
                continue
            for mro in self.program.classes[value.cls].mros:
                for name in chain:
                    members = self.program.resolve_on_mro(mro, name)
                    if not members or all(m.kind == EXTERNAL_MEMBER and m.owner == "builtins.object" for m in members):
                        continue
                    for member in members:
                        if member.kind in (METHOD, STATIC, CLASSMETHOD):
                            if is_format:
                                eff_ops: Sequence[Values] = (
                                    ((operands[0],) if operands else (EMPTY,)) if name == "__format__" else ()
                                )
                            else:
                                eff_ops = operands
                            found.append(self.invoke_member(PROTOCOL, member, value, node, eff_ops, name))
                    break
        element_chain = CONTAINER_PROTOCOLS.get(chain)
        if element_chain is not None:
            contained = self._contained(values, element_chain == HASH)
            if contained:
                self.protocol(contained, element_chain, node)
        return join(*found)

    def _contained(self, values: Values, hashing: bool) -> Values:
        pending = list(values)
        seen = set()
        while pending:
            value = pending.pop()
            if isinstance(value, Tup):
                items = join(*value.items)
            elif isinstance(value, SeqT):
                items = value.elems
            elif hashing:
                continue
            elif isinstance(value, DictView):
                items = self.elements(value)
            elif calls.is_dict_site(value):
                assert isinstance(value, Site)
                items = join(calls.dict_read_keys(self, value), calls.dict_read_map(self, value).all_values())
            elif isinstance(value, Site):
                items = self.solver.read(("elems", value))
            elif isinstance(value, MapT):
                items = join(value.keys, value.values)
            else:
                continue
            pending.extend(items - seen)
            seen.update(items)
        return frozenset(
            value
            for value in seen
            if not isinstance(value, (Tup, SeqT, Site, MapT, KeyMap, LazyIter, ContainerMethod, DictView))
        )

    def binary(self, left: Values, chain: Chain, right: Values, reflected: str, node: ast.AST) -> Values:
        found = [self.protocol(left, chain, node, (right,))]
        real_left = left - {NONE_VAL}
        for value in right:
            if isinstance(value, Inst) and (not real_left or any(other != value for other in real_left)):
                found.append(self.protocol(frozenset({value}), (reflected,), node, (left,)))
        return join(*found)

    def compare(self, left: Values, operator: type, right: Values, node: ast.AST) -> None:
        left_chain, right_chain = COMPARE_OPERATORS[operator]
        self.protocol(left, left_chain, node, (right,))
        self.protocol(right, right_chain, node, (left,))

    def iterator(self, values: Values, node: ast.AST, protocol: IteratorProtocol = FORWARD) -> Values:
        method, prepare = protocol
        found: List[Values] = []
        for value in values:
            if calls.is_dict_site(value):
                assert isinstance(value, Site)
                found.append(frozenset({DictView("keys", frozenset({value}))}))
            elif isinstance(value, (LazyIter, DictView, Site, Tup, SeqT, MapT)):
                found.append(frozenset({value}))
            elif isinstance(value, Inst):
                for mro in self.program.classes[value.cls].mros:
                    members = self.program.resolve_on_mro(mro, method)
                    if members:
                        for member in members:
                            if member.kind in (METHOD, STATIC, CLASSMETHOD):
                                found.append(self.invoke_member(PROTOCOL, member, value, node, detail=method))
                        continue
                    single = frozenset({value})
                    self.protocol(single, prepare, node)
                    found.append(frozenset({LazyIter("seqiter", EMPTY, (slot_present(single),))}))
            else:
                elements = self.elements(value)
                if elements:
                    found.append(frozenset({SeqT(elements)}))
        return join(*found)

    def advance(self, iterators: Values, node: ast.AST) -> Values:
        parts = [self.protocol(iterators, ("__next__",), node)]
        for value in iterators:
            if isinstance(value, LazyIter):
                parts.append(calls.consume_lazy_iter(self, value, node))
            else:
                parts.append(self.elements(value))
        return join(*parts)

    def iterate(self, values: Values, node: ast.AST) -> Values:
        return self.advance(self.iterator(values, node), node)

    def contains(self, values: Values, needle: Values, node: ast.AST) -> None:
        members = frozenset(
            value
            for value in values
            if isinstance(value, Inst) and self._has_callable_member(value.cls, "__contains__")
        )
        self.protocol(members, ("__contains__",), node, (needle,))
        calls.hash_keys(w=self, containers=values, keys=needle, node=node)
        self.compare(self.iterate(values - members, node), ast.Eq, needle, node)

    def _has_callable_member(self, cid: str, name: str) -> bool:
        return any(m.kind in (METHOD, STATIC, CLASSMETHOD) for m in self.program.resolve_members(cid, name))

    def elements(self, value: Value) -> Values:
        if isinstance(value, DictView):
            if value.kind == "keys":
                return join(*(calls.dict_read_keys(self, s) for s in value.sites))
            if value.kind == "values":
                return join(*(calls.dict_read_map(self, s).all_values() for s in value.sites))
            return join(
                *(
                    frozenset({Tup((calls.dict_read_keys(self, s), calls.dict_read_map(self, s).all_values()))})
                    for s in value.sites
                )
            )
        if calls.is_dict_site(value):
            assert isinstance(value, Site)
            return calls.dict_read_keys(self, value)
        if isinstance(value, Site):
            return self.solver.read(("elems", value))
        if isinstance(value, SeqT):
            return value.elems
        if isinstance(value, MapT):
            return value.keys
        if isinstance(value, Tup):
            return join(*value.items)
        return EMPTY
