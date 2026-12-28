"""语句遍历：赋值与拆包、统一 ``Snapshot`` 分支/循环回边不动点、``try/finally`` 退出环境分离、import、def 与 class。"""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Sequence, Tuple

from . import calls
from .ast_nodes import FUNCTION_NODES, constant_int, subscript_index
from .exprs import binary_value, subscript_load
from .frames import Frame, LoopExits, Snapshot, TryFinallyFrame
from .model import CALLBACK, DECORATOR
from .program import (
    ATTR,
    CACHED_PROPERTY,
    CLASSMETHOD,
    GENERATED_INIT,
    GETTER,
    METHOD,
    STATIC,
    ClassInfo,
    FunctionInfo,
)
from .protocols import (
    BINARY_OPERATORS,
    EXTERNAL_CALLBACK_PROPERTIES,
    EXTERNAL_CALLBACKS,
    SUBSCRIPT_MEMBERS,
    TRUTH,
)
from .solver import class_attr_key, field_default_key, field_factory_key, field_key, param_key, return_key
from .source_ast import OVERLOAD_EXTERNAL_SYMBOLS, is_always_true_test, iter_signature_annotations, runtime_if_branches
from .type_hints import annotation_values, type_comment_values
from .values import (
    EMPTY,
    ClassObj,
    ExternalRef,
    Func,
    Inst,
    MapT,
    Method,
    PartialV,
    SeqT,
    Site,
    Tup,
    Value,
    Values,
    join,
)

if TYPE_CHECKING:
    from .walker import Walker

Handler = Callable[["Walker", ast.AST], None]
_IN_PLACE_ADDS: Dict[str, Tuple[type, ...]] = {"list": (ast.Add,), "set": (ast.BitOr, ast.BitXor)}
_BUILTIN_CONTAINER_FACTORIES: Dict[str, str] = {
    "builtins.list": "list",
    "builtins.dict": "dict",
    "builtins.set": "set",
}
_MAX_LOOP_ITERS = 16


def _expr(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.Expr)
    w.ev(node.value)


def _assign(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.Assign)
    values, sync_slots = w.ev_sync(node.value)
    if node.type_comment:
        values = join(values, type_comment_values(w.program, w.frame.scope, w.module, node.type_comment))
    p_aliases = w.expr_param_aliases(node.value)
    for target in node.targets:
        w.bind(target, values, value_sync_slots=sync_slots, value_param_aliases=p_aliases)


def _eval_dataclass_field_rhs(w: Walker, node: ast.AnnAssign, spec) -> Tuple[Values, Values]:
    """求值 ``@dataclass`` 字段右侧：普通默认值与 ``default_factory`` 分别求值，绝不在类定义期提前调用工厂。"""
    if spec.factory_expr is not None:
        if isinstance(node.value, ast.Call):
            w.ev(node.value.func, callee=True)
            for arg in node.value.args:
                w.ev(arg)
            for kw in node.value.keywords:
                if kw.arg != "default_factory":
                    w.ev(kw.value)
        return EMPTY, w.ev(spec.factory_expr, callee=True)
    return (w.ev(node.value) if node.value is not None else EMPTY), EMPTY


def _ann_assign(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.AnnAssign)
    declared = annotation_values(w.program, w.frame.scope, w.module, node.annotation)
    target = node.target
    frame = w.frame
    if isinstance(target, ast.Name) and frame.cls is not None:
        spec = next((s for s in frame.cls.fields if s.name == target.id), None)
        if spec is not None and frame.cls.is_dataclass:
            default_vals, factory_vals = _eval_dataclass_field_rhs(w, node, spec)
            if spec.default_expr is not None and default_vals:
                calls.publish_escaping_values(w, default_vals)
                w.solver.write(field_default_key(frame.cls.cid, target.id), default_vals)
            if spec.factory_expr is not None and factory_vals:
                calls.publish_escaping_values(w, factory_vals)
                w.solver.write(field_factory_key(frame.cls.cid, target.id), factory_vals)
                if not spec.is_initvar:
                    builtin_sites = {
                        Site(
                            w.rel,
                            spec.factory_expr.lineno,
                            spec.factory_expr.col_offset,
                            _BUILTIN_CONTAINER_FACTORIES[v.name],
                        )
                        for v in factory_vals
                        if isinstance(v, ExternalRef) and v.name in _BUILTIN_CONTAINER_FACTORIES
                    }
                    if builtin_sites:
                        w.solver.write(field_key(frame.cls.cid, target.id), frozenset(builtin_sites))
            if not spec.is_initvar and declared:
                w.solver.write(field_key(frame.cls.cid, target.id), declared)
            # 开放 @dataclass（0 构造调用）在收敛补充阶段按需注入默认值与工厂产物
            if not spec.is_initvar and frame.cls.cid in w.solver.open_dataclass_cids:
                if spec.default_expr is not None and default_vals:
                    w.solver.write(field_key(frame.cls.cid, target.id), default_vals)
                if spec.factory_expr is not None and factory_vals:
                    fac_res = calls.invoke(w, factory_vals, spec.factory_expr, calls.library_pack(()))
                    if fac_res:
                        calls.publish_escaping_values(w, fac_res)
                        w.solver.write(field_key(frame.cls.cid, target.id), fac_res)
            # @dataclass(init=False) / 手写 __init__ / 字段 init=False 保留真实类属性；生成 __init__ 的 init=True 字段不污染显式覆盖实例
            has_gen_init = any(m.kind == GENERATED_INIT for m in frame.cls.members.get("__init__", ()))
            if (
                (not has_gen_init or not spec.init)
                and spec.default_expr is not None
                and target.id not in frame.cls.removed_field_attrs
            ):
                frame.names[target.id] = join(declared, default_vals)
                frame.maybe_unbound.discard(target.id)
            return
        rhs = w.ev(node.value) if node.value is not None else EMPTY
        values = join(declared, rhs) if node.value is not None else declared
        if node.value is not None:
            if spec is not None:
                if spec.has_default and rhs:
                    calls.publish_escaping_values(w, rhs)
                    w.solver.write(field_default_key(frame.cls.cid, target.id), rhs)
                if not spec.is_initvar and values:
                    calls.publish_escaping_values(w, values)
                    w.solver.write(field_key(frame.cls.cid, target.id), values)
            if target.id not in frame.cls.removed_field_attrs:
                frame.names[target.id] = values
                frame.maybe_unbound.discard(target.id)
        elif spec is None or not spec.is_initvar:
            # 裸类型注解 x: T 只声明实例字段类型，不产生类属性。
            w.solver.write(field_key(frame.cls.cid, target.id), declared)
    elif node.value is not None:
        rhs, rhs_sync = w.ev_sync(node.value)
        w.bind(
            target,
            join(declared, rhs),
            value_sync_slots=rhs_sync,
            value_param_aliases=w.expr_param_aliases(node.value),
        )
    elif isinstance(target, ast.Name) and frame.function is not None:
        frame.names[target.id] = declared


def _aug_assign(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.AugAssign)
    w.record_may_raise_point()
    target = node.target
    if isinstance(target, ast.Name):
        current = w.load_name(target.id, target, callee=True)
    elif isinstance(target, ast.Attribute):
        current = w.attribute_load(w.ev(target.value), target.attr, target, callee=True)
    else:
        assert isinstance(target, ast.Subscript)
        index = subscript_index(target)
        current = subscript_load(w, w.ev(target.value), index, w.ev(index), target)
    value, val_sync = w.ev_sync(node.value)
    forward, _reflected, inplace = BINARY_OPERATORS[type(node.op)]
    sites = frozenset(site for site in current if isinstance(site, Site))
    mult_n = constant_int(node.value) if isinstance(node.op, ast.Mult) else None
    for site in sites:
        if isinstance(node.op, _IN_PLACE_ADDS.get(site.kind, ())):
            rhs_cap = calls.iter_len_cap(w, value)
            elem_vals, elem_sync = w.iterate_sync(value, node, iter_sync_slots=val_sync)
            calls.add_elements(
                w,
                site,
                elem_vals,
                node,
                count=rhs_cap,
                sync_slots=elem_sync,
            )
        elif site.kind == "list" and isinstance(node.op, ast.Mult):
            if (mult_n is None or mult_n > 1) and calls.site_len_cap(w, site) > 0:
                calls.add_elements(w, site, EMPTY, node, count=2)
    others = current - sites
    result: Values = sites
    if others or not current:
        result = join(sites, binary_value(w, others, value, node.op, (inplace, forward), node))
    w.bind(target, result)


def _for(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, (ast.For, ast.AsyncFor))
    w.record_may_raise_point()
    iter_vals, iter_slots = w.ev_sync(node.iter)
    iterators = w.iterator(iter_vals, node.iter)
    header = w.snapshot()
    exit_breaks: List[Snapshot] = []
    w.loop_depth += 1
    for _ in range(_MAX_LOOP_ITERS):
        w.restore(header)
        w.reachable = True
        w.record_may_raise_point()
        elements, elem_slots = w.advance_sync(iterators, node.iter, iter_sync_slots=iter_slots)
        if node.type_comment:
            elements = join(elements, type_comment_values(w.program, w.frame.scope, w.module, node.type_comment))
        w.bind(node.target, elements, value_sync_slots=elem_slots)
        w.record_except_point()
        exits = LoopExits()
        w.loop_stack.append(exits)
        w.body(node.body)
        w.loop_stack.pop()
        exit_breaks.extend(exits.breaks)
        backedges = list(exits.continues)
        if w.reachable:
            backedges.append(w.snapshot())
        next_header = w.merge_snapshots(header, *backedges) if backedges else header
        if next_header == header:
            break
        header = next_header
    w.loop_depth -= 1
    w.restore(header)
    w.reachable = True
    w.body(node.orelse)
    post_snaps: List[Snapshot] = []
    if w.reachable:
        post_snaps.append(w.snapshot())
    post_snaps.extend(exit_breaks)
    if post_snaps:
        w.apply_merged(*post_snaps)
        w.reachable = True
    else:
        w.reachable = False


def _while(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.While)
    always_true = is_always_true_test(node.test)
    pre_loop = w.snapshot()
    header = pre_loop
    after_test = pre_loop
    exit_breaks: List[Snapshot] = []
    w.loop_depth += 1
    for _ in range(_MAX_LOOP_ITERS):
        w.restore(header)
        w.reachable = True
        if not always_true:
            w.protocol(w.ev(node.test), TRUTH, node.test)
            after_test = w.snapshot()
        exits = LoopExits()
        w.loop_stack.append(exits)
        w.body(node.body)
        w.loop_stack.pop()
        exit_breaks.extend(exits.breaks)
        backedges = list(exits.continues)
        if w.reachable:
            backedges.append(w.snapshot())
        next_header = w.merge_snapshots(pre_loop, *backedges) if backedges else pre_loop
        if next_header == header:
            break
        header = next_header
    w.loop_depth -= 1
    post_snaps: List[Snapshot] = []
    if not always_true:
        w.restore(after_test)
        w.reachable = True
        w.body(node.orelse)
        if w.reachable:
            post_snaps.append(w.snapshot())
    post_snaps.extend(exit_breaks)
    if post_snaps:
        w.apply_merged(*post_snaps)
        w.reachable = True
    else:
        w.reachable = False


def _if(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.If)
    branches = runtime_if_branches(node, w.module.tc_ifs)
    if len(branches) == 1:
        w.body(branches[0])
        return
    w.protocol(w.ev(node.test), TRUTH, node.test)
    before = w.snapshot()
    w.body(node.body)
    body_falls = w.reachable
    after_body = w.snapshot()
    w.restore(before)
    w.reachable = True
    w.body(node.orelse)
    else_falls = w.reachable
    after_else = w.snapshot()
    if body_falls and else_falls:
        w.apply_merged(after_body, after_else)
        w.reachable = True
    elif body_falls:
        w.restore(after_body)
        w.reachable = True
    elif else_falls:
        w.restore(after_else)
        w.reachable = True
    else:
        w.reachable = False


def _with_item_comment_values(comment_vals: Values, count: int, index: int) -> Values:
    if not comment_vals or count <= 1:
        return comment_vals
    parts: List[Values] = []
    for val in comment_vals:
        if isinstance(val, Tup) and len(val.items) == count:
            parts.append(val.items[index])
        else:
            parts.append(frozenset({val}))
    return join(*parts)


def _fn_always_returns_falsy(fn: FunctionInfo) -> bool:
    """判断仓内 ``__exit__`` / ``__aexit__`` 是否静态确定恒返回假值（无 return 或全返回常量假值）。"""
    node = fn.node
    if not isinstance(node, FUNCTION_NODES):
        return False
    stack: List[ast.AST] = list(node.body)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (*FUNCTION_NODES, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(cur, ast.Return):
            if cur.value is None:
                continue
            if isinstance(cur.value, ast.Constant) and not bool(cur.value.value):
                continue
            return False
        stack.extend(ast.iter_child_nodes(cur))
    return True


def _cm_may_suppress(w: Walker, managers: Values, leave_name: str) -> bool:
    """判断上下文管理器是否可能返回真值抑制异常：外部/未知 CM 或仓内未证恒假 ``__exit__`` 均返回 True。"""
    if not managers:
        return True
    for val in managers:
        if not isinstance(val, Inst):
            return True
        members = w.program.resolve_members(val.cls, leave_name)
        if not members:
            return True
        for member in members:
            if member.kind not in (METHOD, STATIC, CLASSMETHOD) or member.function is None:
                return True
            if not _fn_always_returns_falsy(member.function):
                return True
    return False


def _with(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, (ast.With, ast.AsyncWith))
    enter, leave = ("__aenter__", "__aexit__") if isinstance(node, ast.AsyncWith) else ("__enter__", "__exit__")
    comment_vals = (
        type_comment_values(w.program, w.frame.scope, w.module, node.type_comment) if node.type_comment else EMPTY
    )
    with_vars = [idx for idx, item in enumerate(node.items) if item.optional_vars is not None]
    var_pos = {idx: pos for pos, idx in enumerate(with_vars)}
    may_suppress = False
    raise_acc: List[Snapshot] = []
    pushed_acc = False
    for idx, item in enumerate(node.items):
        manager = w.ev(item.context_expr)
        entered = [w.protocol(manager, (enter,), item.context_expr)]
        w.protocol(manager, (leave,), item.context_expr)
        entered.extend(value.elems for value in manager if isinstance(value, SeqT))
        item_suppresses = _cm_may_suppress(w, manager, leave)
        if item_suppresses and not pushed_acc:
            w.with_raise_acc_stack.append((len(w.frames), raise_acc))
            pushed_acc = True
            may_suppress = True
        if item.optional_vars is not None:
            item_comment = _with_item_comment_values(comment_vals, len(with_vars), var_pos[idx])
            w.bind(item.optional_vars, join(*entered, item_comment))
    w.body(node.body)
    if pushed_acc:
        w.with_raise_acc_stack.pop()
        if raise_acc and w.with_raise_acc_stack:
            w.record_may_raise_point()
    if may_suppress and raise_acc:
        if w.reachable:
            w.apply_merged(w.snapshot(), *raise_acc)
        else:
            w.apply_merged(*raise_acc)
            w.reachable = True


def _exception_instances(values: Values) -> Values:
    found = set()
    for value in values:
        if isinstance(value, ClassObj):
            found.add(Inst(value.cls))
        elif isinstance(value, Tup):
            found.update(Inst(item.cls) for items in value.items for item in items if isinstance(item, ClassObj))
    return frozenset(found)


def _try(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.Try)
    has_finally = bool(node.finalbody)
    fin_frame: Optional[TryFinallyFrame] = None
    if has_finally:
        fin_frame = TryFinallyFrame(loop_depth=len(w.loop_stack))
        w.finally_stack.append(fin_frame)

    before = w.snapshot()
    try_acc: List[Snapshot] = [before]
    w.except_acc_stack.append((len(w.frames), try_acc))
    w.body(node.body)
    w.except_acc_stack.pop()
    body_falls = w.reachable
    after_body = w.snapshot()
    try_acc.append(after_body)
    try_abrupt = w.merge_snapshots(*try_acc)

    has_bare_except = any(h.type is None for h in node.handlers)
    uncaught_acc: List[Snapshot] = [] if has_bare_except else [try_abrupt]

    handler_ends: List[Snapshot] = []
    for handler in node.handlers:
        w.restore(try_abrupt)
        w.reachable = True
        h_acc: List[Snapshot] = [try_abrupt]
        w.except_acc_stack.append((len(w.frames), h_acc))
        types = w.ev(handler.type) if handler.type is not None else EMPTY
        if handler.name:
            w.parents.append(handler)
            w.bind_name(handler.name, _exception_instances(types), handler)
            w.parents.pop()
            w.record_except_point()
        w.body(handler.body)
        w.except_acc_stack.pop()
        h_snap = w.snapshot()
        h_acc.append(h_snap)
        uncaught_acc.extend(h_acc)
        if w.reachable:
            handler_ends.append(h_snap)

    post_snaps: List[Snapshot] = list(handler_ends)
    if body_falls:
        w.restore(after_body)
        w.reachable = True
        e_acc: List[Snapshot] = [after_body]
        w.except_acc_stack.append((len(w.frames), e_acc))
        w.body(node.orelse)
        w.except_acc_stack.pop()
        e_snap = w.snapshot()
        e_acc.append(e_snap)
        uncaught_acc.extend(e_acc)
        if w.reachable:
            post_snaps.append(e_snap)

    if not has_finally:
        if uncaught_acc and w.except_acc_stack:
            w.except_acc_stack[-1][1].append(w.merge_snapshots(*uncaught_acc))
        if post_snaps:
            w.apply_merged(*post_snaps)
            w.reachable = True
        else:
            w.reachable = False
        return

    assert fin_frame is not None
    w.finally_stack.pop()

    # 1. 提前 return：经 finally 修正；仅当 finally 正常落出（未被 return/raise 覆写）时才提交原返回值与闭包出口
    if fin_frame.returns:
        ret_vals = [rv for rv, _snap in fin_frame.returns if rv is not None]
        ret_snaps = [snap for _rv, snap in fin_frame.returns]
        w.apply_merged(*ret_snaps)
        w.reachable = True
        w.body(node.finalbody)
        if w.reachable:
            merged_ret = join(*ret_vals) if ret_vals else None
            if w.finally_stack:
                w.finally_stack[-1].returns.append((merged_ret, w.snapshot()))
            else:
                if merged_ret is not None:
                    calls.publish_escaping_values(w, merged_ret)
                    w.mark_escaped_values(merged_ret)
                    w.returns.append(merged_ret)
                w.nl_return_snaps.append(dict(w.nl_writes))
                w.def_return_params.append(w.def_called_params)
                w.write_closure_exit()

    # 2. 提前 break / continue 经 finally 修正后再转发到外层循环或外层 finally
    if fin_frame.breaks:
        w.apply_merged(*fin_frame.breaks)
        w.reachable = True
        w.body(node.finalbody)
        if w.reachable:
            _emit_break(w, w.snapshot())
    if fin_frame.continues:
        w.apply_merged(*fin_frame.continues)
        w.reachable = True
        w.body(node.finalbody)
        if w.reachable:
            _emit_continue(w, w.snapshot())

    # 3. 异常路径进入 finally：仅分析 finally 内部引用，外层还有 try 时经 finally 转换后继续向上传递
    post_env = w.merge_snapshots(*post_snaps) if post_snaps else None
    if uncaught_acc:
        abrupt_env = w.merge_snapshots(*uncaught_acc)
        if post_env is None or abrupt_env != post_env or w.except_acc_stack:
            w.restore(abrupt_env)
            w.reachable = True
            w.body(node.finalbody)
            if w.reachable and w.except_acc_stack:
                w.except_acc_stack[-1][1].append(w.snapshot(w.except_acc_stack[-1][0]))

    # 4. 正常落出后继：必须且只能由 post_env 经过 finally 转换得到
    if post_env is not None:
        w.restore(post_env)
        w.reachable = True
        w.body(node.finalbody)
    else:
        w.reachable = False


def _emit_break(w: Walker, snap: Snapshot) -> None:
    if w.finally_stack and w.finally_stack[-1].loop_depth == len(w.loop_stack):
        w.finally_stack[-1].breaks.append(snap)
    elif w.loop_stack:
        w.loop_stack[-1].breaks.append(snap)


def _emit_continue(w: Walker, snap: Snapshot) -> None:
    if w.finally_stack and w.finally_stack[-1].loop_depth == len(w.loop_stack):
        w.finally_stack[-1].continues.append(snap)
    elif w.loop_stack:
        w.loop_stack[-1].continues.append(snap)


def _return(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.Return)
    val = w.ev(node.value) if node.value is not None else None
    if w.finally_stack:
        w.finally_stack[-1].returns.append((val, w.snapshot()))
    else:
        if val is not None:
            calls.publish_escaping_values(w, val)
            w.mark_escaped_values(val)
            w.returns.append(val)
        w.nl_return_snaps.append(dict(w.nl_writes))
        w.def_return_params.append(w.def_called_params)
        w.write_closure_exit()
    w.reachable = False


def _break(w: Walker, node: ast.AST) -> None:
    _emit_break(w, w.snapshot())
    w.reachable = False


def _continue(w: Walker, node: ast.AST) -> None:
    _emit_continue(w, w.snapshot())
    w.reachable = False


def _test(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.Assert)
    w.record_may_raise_point()
    w.protocol(w.ev(node.test), TRUTH, node.test)
    if node.msg is not None:
        w.ev(node.msg)


def _delete(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.Delete)
    w.record_may_raise_point()
    for target in node.targets:
        w.parents.append(target)
        if isinstance(target, ast.Name):
            w.delete_name(target.id, target)
        elif isinstance(target, ast.Attribute):
            w.attribute_delete(w.ev(target.value), target.attr, target)
        elif isinstance(target, ast.Subscript):
            receivers = w.ev(target.value)
            index = subscript_index(target)
            key = w.ev(index)
            w.protocol(receivers, (SUBSCRIPT_MEMBERS[ast.Del],), target, (key,))
            calls.hash_keys(w, receivers, key, target)
            for receiver in receivers:
                if calls.is_dict_site(receiver):
                    assert isinstance(receiver, Site)
                    calls.dict_delete_key(
                        w, receiver, calls.constant_key(index), strong=calls.can_strong_update(w, receivers, receiver)
                    )
        w.parents.pop()


def _import(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.Import)
    w.record_may_raise_point()
    index = w.program.index
    for alias in node.names:
        bound = alias.asname or alias.name.split(".")[0]
        target = alias.name if alias.asname else bound
        w.bind_name(
            bound,
            w.program.symbol_values(index.imported_module(target, importer_rel=w.rel)),
            node,
            var_origins=frozenset(),
        )


def _import_from(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.ImportFrom)
    w.record_may_raise_point()
    raw_base = w.module.import_base(node)
    index = w.program.index
    importer_rel = w.rel if node.level == 0 else ""
    base = index.resolve_import_target(importer_rel, raw_base)
    src_info = index.by_name.get(base)
    for alias in node.names:
        if alias.name == "*":
            continue
        if src_info is not None and (
            alias.name in src_info.top_bindings or not index.is_module(f"{base}.{alias.name}")
        ):
            vals, origins = w.module_export_values_and_origins(src_info, alias.name)
        else:
            symbols = index.imported_symbols(raw_base, alias.name, importer_rel=importer_rel)
            vals = w.program.symbol_values(symbols)
            origins = frozenset()
        w.bind_name(alias.asname or alias.name, vals, node, var_origins=origins)


def _is_in_repo_decorator(callee: Value) -> bool:
    if isinstance(callee, (Func, Method, ClassObj, Inst)):
        return True
    if isinstance(callee, PartialV):
        return _is_in_repo_decorator(callee.func)
    return False


def _is_runtime_overload(callees: Values) -> bool:
    return bool(callees) and all(isinstance(v, ExternalRef) and v.name in OVERLOAD_EXTERNAL_SYMBOLS for v in callees)


def _apply_decorators(
    w: Walker,
    decorators: Sequence[ast.expr],
    dec_values: Sequence[Values],
    value: Values,
    *,
    is_class: bool,
    fallback_qual: Optional[str] = None,
    skip_transparent_fn: Optional[Callable[[ast.expr, Values], bool]] = None,
) -> Values:
    """函数与类共用装饰器应用链路：统一经 ``calls.invoke``（天然支持 ``PartialV`` 等可调用体）。"""
    for decorator, callees in reversed(list(zip(decorators, dec_values))):
        if skip_transparent_fn is not None and skip_transparent_fn(decorator, callees):
            continue
        in_repo = frozenset(c for c in callees if _is_in_repo_decorator(c))
        has_unknown = (not callees) or (len(in_repo) < len(callees))
        if has_unknown and fallback_qual is not None:
            w.solver.mark_escaped(fallback_qual)
            w.record(DECORATOR, fallback_qual, decorator)
        if in_repo:
            result = calls.invoke(w, in_repo, decorator, calls.library_pack((value,)))
            if is_class:
                if result:
                    value = result
            else:
                value = join(result, value) if has_unknown else result
    return value


def _eval_eager_annotations(w: Walker, function: FunctionInfo, node: ast.AST, is_stub: bool) -> None:
    """非 ``from __future__ import annotations`` 模块在定义执行点对签名注解真实求值一次。

    模块级与类方法的静态类型播种保留在 ``solver._seed``，此处仅做运行期求值；
    非存根嵌套函数复用单次求值暂存的节点抽象值解释类型，结束后立即释放。
    """
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    args = node.args
    interpret = function.has_enclosing_function and not is_stub
    for arg, expr in iter_signature_annotations(node):
        if not interpret:
            w.ev(expr)
            continue
        captured = w.eval_with_capture(expr)
        vals = annotation_values(w.program, w.frame.scope, w.module, expr, def_node=node, evaluated_nodes=captured)
        if not vals:
            continue
        if arg is None:
            w.solver.write(return_key(function.qual), vals)
        elif arg is args.vararg:
            w.solver.write(param_key(function.qual, arg.arg), frozenset({SeqT(vals)}))
        elif arg is args.kwarg:
            w.solver.write(param_key(function.qual, arg.arg), frozenset({MapT(EMPTY, vals)}))
        else:
            w.solver.write(param_key(function.qual, arg.arg), vals)


def _function_def(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    function = w.program.functions[id(node)]
    decorators = [w.ev(decorator) for decorator in node.decorator_list]
    calls.write_defaults(w, function)
    runtime_overload = any(_is_runtime_overload(callees) for callees in decorators)
    is_stub = id(node) in w.module.overload_stub_nodes or runtime_overload
    if not function.module.has_future_annotations:
        _eval_eager_annotations(w, function, node, is_stub)
    value: Values = frozenset({Func(function.qual)})
    value = _apply_decorators(
        w,
        node.decorator_list,
        decorators,
        value,
        is_class=False,
        fallback_qual=function.qual,
        skip_transparent_fn=lambda dec, callees: (
            _is_runtime_overload(callees) or w.program.is_transparent(function, dec, callees=callees)
        ),
    )
    if not is_stub:
        w.bind_name(node.name, value, node)


def _class_def(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.ClassDef)
    cls = w.program.class_by_node.get(id(node))
    decorators = [w.ev(decorator) for decorator in node.decorator_list]
    for part in [*node.bases, *(keyword.value for keyword in node.keywords)]:
        w.ev(part)
    class_frame = Frame(w.module.scopes[id(node)], w.frame.source_qual, cls=cls)
    w.frames.append(class_frame)
    saved_reachable = w.reachable
    w.reachable = True
    w.body(node.body)
    w.reachable = saved_reachable
    w.frames.pop()
    value: Values = frozenset({ClassObj(cls.cid)}) if cls is not None else EMPTY
    if cls is not None:
        for name, values in class_frame.names.items():
            members = cls.members.get(name, ())
            if any(m.kind == ATTR for m in members):
                calls.publish_escaping_values(w, values)
                w.mark_escaped_values(values)
                w.solver.write(class_attr_key(cls.cid, name), values)
        _invoke_class_callbacks(w, cls)
        value = _apply_decorators(w, node.decorator_list, decorators, value, is_class=True)
    w.bind_name(node.name, value, node)


def _invoke_class_callbacks(w: Walker, cls: ClassInfo) -> None:
    """类的混合 MRO 上有登记的外部基类时，经唯一成员提供者调用回调方法或读取回调 property。"""
    seen_ext = set()
    for mro in cls.mros:
        for ext_base in mro:
            if ext_base in w.program.classes or ext_base in seen_ext:
                continue
            seen_ext.add(ext_base)
            callback_names = EXTERNAL_CALLBACKS.get(ext_base)
            if callback_names:
                for name in sorted(callback_names):
                    for member in w.program.resolve_members(cls.cid, name):
                        w.invoke_member(CALLBACK, member, Inst(cls.cid), cls.node, detail=ext_base)
            property_names = EXTERNAL_CALLBACK_PROPERTIES.get(ext_base)
            if property_names:
                for name in sorted(property_names):
                    for member in w.program.resolve_members(cls.cid, name):
                        if member.kind in (GETTER, CACHED_PROPERTY) and member.getter is not None:
                            w.call_member(CALLBACK, member.getter, Inst(cls.cid), cls.node, detail=ext_base)


def _raise(w: Walker, node: ast.AST) -> None:
    assert isinstance(node, ast.Raise)
    for part in (node.exc, node.cause):
        if part is not None:
            w.ev(part)
    w.record_may_raise_point()
    w.flush_may_raise_snapshot()
    w.reachable = False


def _nothing(w: Walker, node: ast.AST) -> None:
    return None


STATEMENTS: Dict[type, Handler] = {
    ast.Expr: _expr,
    ast.Assign: _assign,
    ast.AnnAssign: _ann_assign,
    ast.AugAssign: _aug_assign,
    ast.For: _for,
    ast.AsyncFor: _for,
    ast.While: _while,
    ast.If: _if,
    ast.With: _with,
    ast.AsyncWith: _with,
    ast.Try: _try,
    ast.Return: _return,
    ast.Assert: _test,
    ast.Delete: _delete,
    ast.Import: _import,
    ast.ImportFrom: _import_from,
    ast.FunctionDef: _function_def,
    ast.AsyncFunctionDef: _function_def,
    ast.ClassDef: _class_def,
    ast.Raise: _raise,
    ast.Global: _nothing,
    ast.Nonlocal: _nothing,
    ast.Pass: _nothing,
    ast.Break: _break,
    ast.Continue: _continue,
}
