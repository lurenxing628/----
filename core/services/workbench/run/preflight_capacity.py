"""Read-only bounded nominal capacity overview and shared expandable-window diagnostics.

两者共用内核 ``CMD_PREFLIGHT`` 的同一条链路推进（超节点拓扑、静态资源池、范围外未证占用、固定后道上界与
``MAX_CALENDAR_DATES`` 视界内的真实班段）：排产检查在它唯一的一帧里要概览（``chain_rows`` 编链路行、
``preflight_capacity_overview`` 复原概览与提醒），Worker 跳过诊断按一次排产的业务准备单独发一帧
（``diagnose_skipped_window_hard_reasons``）。
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import (
    AbstractSet,
    Any,
    Collection,
    Dict,
    FrozenSet,
    Hashable,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from core.infrastructure import wire_codec
from core.infrastructure.wire_codec import PfChainRow, PfFixedRow, PreflightResponse
from core.models.batch import RUSH_BATCH_PRIORITIES
from core.models.duration import rounded_days, rounded_hours, rounded_scaled_hours, standard_demand_us
from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME, FIXED_SUCCESSOR_DEADLINE_EXCEEDED
from core.models.workbench_load_limits import MAX_CALENDAR_DATES
from core.models.workbench_preflight import RunDates, issue
from core.services.workbench.facts.calendar_days import epoch_date, epoch_day
from core.services.workbench.facts.preflight_frame import PfOp, PreflightFrame, op_fields
from core.shared.local_datetime import datetime_to_us

from .input import PreparedBusinessInput
from .input_execution import AUTO_ASSIGN_MISSING_MACHINE_POOL, AUTO_ASSIGN_NO_OPERATOR_COMBINATION

_WINDOW_SKIP_CODES = frozenset({"ready_after_window", "material_after_window"})
#: 跳过行仍可能排进至少要带的问题码之一：越窗齐套/到料或前道排除（内核 ``windowBits``）。
_EXPANDABLE_SKIP_CODES = _WINDOW_SKIP_CODES | {"predecessor_excluded"}
_RESOURCE_GAP_CODES = frozenset(
    {"machine_missing", "operator_missing", "operator_skill_missing", "machine_authorization_missing"}
)

_HARD_REASONS = {
    wire_codec.PF_HARD_INTERVAL_UNKNOWN: "execution_resource_interval_unknown",
    wire_codec.PF_HARD_MISSING_MACHINE_POOL: AUTO_ASSIGN_MISSING_MACHINE_POOL,
    wire_codec.PF_HARD_NO_OPERATOR_COMBINATION: AUTO_ASSIGN_NO_OPERATOR_COMBINATION,
    wire_codec.PF_HARD_FIXED_SUCCESSOR_DEADLINE: FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
    wire_codec.PF_HARD_CALENDAR_NO_WORKING_TIME: CALENDAR_NO_WORKING_TIME,
}


def occupies_slot(source: str, row: Mapping[str, Any]) -> bool:
    """这道工序这次要占自制工时槽：自制，且既不原样保护、也没被阻断（阻断行的工时可能没填）。"""
    return source == "internal" and row["status"] not in ("protected", "blocked")


def slot_standard_us(
    checks: Any, raw_op: Mapping[str, Any], *, batch_quantity: int, paused_quantity: Optional[int]
) -> int:
    """占槽自制工序这次的标准工时（微秒，排产唯一公式 ``standard_demand_us``）：暂停余段按余段数量 ``paused_quantity``，
    其余（不是暂停余段，``paused_quantity`` 为 None）按目标数量，与资料检查、保留种子复核共用一次计算
    （``PreflightChecks.internal_work_us``）。排产检查编链路行（``chain_rows``）与 Worker 的跳过诊断按同一条规则算。"""
    if paused_quantity is not None:
        return standard_demand_us(raw_op["setup_us"], raw_op["unit_us"], paused_quantity)
    return checks.internal_work_us(raw_op, batch_quantity)


def _batch_ready_days(
    checks: Any,
    ready_check: bool,
    batch_days: Iterable[Tuple[str, Optional[str]]],
) -> Dict[str, Optional[date]]:
    """核齐套时各批的有效齐套日（``PreflightChecks.iso_date``），同批各道工序共用；不核齐套时不解析。"""
    return {batch_id: checks.iso_date(day) for batch_id, day in batch_days} if ready_check else {}


def _row_ready_dates(
    checks: Any,
    ready_check: bool,
    ready_by_batch: Mapping[str, Optional[date]],
    batch_id: str,
    row: Mapping[str, Any],
) -> Tuple[Optional[date], Optional[date]]:
    """核齐套时一行的有效齐套日与物料到齐日（``PreflightChecks.iso_date``，放行下界与链路行纪元日共用）；不核齐套时都没有。"""
    if not ready_check:
        return None, None
    return ready_by_batch[batch_id], checks.iso_date(row["material_ready_date"])


def _own_release(
    start: datetime,
    ready: Optional[date],
    material: Optional[date],
    exec_release: Optional[datetime],
) -> datetime:
    """一行自身的放行下界：排产起点、有效齐套日与物料到齐日零点、暂停余段的放行时刻 ``exec_release`` 里最晚的。"""
    lower = start
    for day in (ready, material):
        if day is not None:
            lower = max(lower, datetime.combine(day, time.min))
    if exec_release is not None:
        lower = max(lower, exec_release)
    return lower


def _allowed_skip_codes(auto_assign: bool) -> FrozenSet[str]:
    """跳过行仍可扩窗排进时允许带的问题码：越窗齐套/到料、前道排除，自动派工时再加缺资源。"""
    return _EXPANDABLE_SKIP_CODES | (_RESOURCE_GAP_CODES if auto_assign else frozenset())


def _has_reachable_internal_candidate(
    pf_ops: Sequence[PfOp],
    rows: Sequence[Mapping[str, Any]],
    *,
    external: Sequence[bool],
    fixed: Sequence[bool],
    auto_assign: bool,
) -> bool:
    """链路推进内核要从排产起点按日历推算的自制行（``chain.go`` 第一遍判可排、又没有固定完工的自制行）可能存在。

    口径同内核超节点拓扑：可移动的合并外协组（外协、有组、非固定、状态不是受保护或阻断）收缩成一个节点，其余每行一个
    节点，收缩后成环的节点不可达。固定行（有固定完工，``fixed``）可达、满足后道而自身不排；其余节点要节点外直接前道都
    可达，且成员按输入状态都可能排进（待排、待派，或跳过且只带越窗、前道排除与自动派工时的缺资源）。判据不看配对池、
    未证资源与上游冲突隔离，是内核可排集合的超集。``pf_ops`` / ``external`` / ``fixed`` 与 ``rows`` 逐行对齐。"""
    allowed = _allowed_skip_codes(auto_assign)

    def candidate(row: Mapping[str, Any]) -> bool:
        if row["status"] in ("eligible", "auto_assign_required"):
            return True
        codes = {item["code"] for item in row["issues"]}
        return row["status"] == "skipped" and bool(codes & _EXPANDABLE_SKIP_CODES) and codes <= allowed

    if not any(not external[i] and not fixed[i] and candidate(row) for i, row in enumerate(rows)):
        return False

    node_of: List[int] = []
    nodes: List[List[int]] = []
    group_node: Dict[Hashable, int] = {}
    for idx, (op, row) in enumerate(zip(pf_ops, rows)):
        if external[idx] and op.group is not None and not fixed[idx] and row["status"] not in ("protected", "blocked"):
            node = group_node.setdefault(op.group, len(nodes))
        else:
            node = len(nodes)
        if node == len(nodes):
            nodes.append([])
        nodes[node].append(idx)
        node_of.append(node)
    pred_nodes = [
        {node_of[p] for m in members for p in pf_ops[m].predecessors} - {k} for k, members in enumerate(nodes)
    ]
    dependents: List[List[int]] = [[] for _ in nodes]
    for k, preds in enumerate(pred_nodes):
        for pred in preds:
            dependents[pred].append(k)
    indegree = [len(preds) for preds in pred_nodes]
    reachable = [False] * len(rows)
    ready = [k for k, degree in enumerate(indegree) if degree == 0]
    while ready:
        k = ready.pop()
        members = nodes[k]
        if fixed[members[0]]:
            reachable[members[0]] = True
        elif all(
            candidate(rows[m]) and all(reachable[p] for p in pf_ops[m].predecessors if node_of[p] != k) for m in members
        ):
            if not external[members[0]]:
                return True
            for m in members:
                reachable[m] = True
        for dependent in dependents[k]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                ready.append(dependent)
    return False


def _evaluate_fixed(
    rows: Sequence[Mapping[str, Any]],
    *,
    ledger_changes_by_op: Mapping[int, Mapping[str, Any]],
    cycles: Collection[int],
    seed_op_ids: AbstractSet[int],
) -> List[bool]:
    """排产检查那一帧各行有没有固定完工（口径同 ``precedence.go`` 的 ``fixedEnd``）：有处置时只看已完工与续占；否则看
    合并外协派生周期；否则看保留种子（取入帧前的保留，内核终态只会更少）。"""
    fixed = []
    for row in rows:
        changes = ledger_changes_by_op.get(row["op_id"])
        if changes is not None:
            fixed.append(changes["disposition_kind"] in ("completed", "continuation"))
        else:
            fixed.append(row["op_id"] in cycles or row["op_id"] in seed_op_ids)
    return fixed


def capacity_evaluable(dates: RunDates) -> bool:
    """排产日期范围不超过 ``MAX_CALENDAR_DATES`` 日时才算名义产能概览。"""
    return (dates.end_date - dates.start.date()).days + 1 <= MAX_CALENDAR_DATES


def _epoch_day(value: Optional[date]) -> Optional[int]:
    return None if value is None else epoch_day(value)


def _external_cycle_us(checks: Any, raw_op: Mapping[str, Any]) -> int:
    """外协行的外协周期（``PreflightChecks.external_cycle_us``，没设为 0）。"""
    cycle_us = checks.external_cycle_us(raw_op)
    return 0 if cycle_us is None else cycle_us


def _optional_us(value: Optional[datetime]) -> Tuple[bool, int]:
    return (False, 0) if value is None else (True, datetime_to_us(value))


def chain_rows(
    frame: PreflightFrame,
    rows: Sequence[Mapping[str, Any]],
    pf_ops: Sequence[PfOp],
    *,
    ops_by_id: Mapping[int, Mapping[str, Any]],
    batches_by_id: Mapping[str, Mapping[str, Any]],
    checks: Any,
    settings: Mapping[str, Any],
    start: datetime,
    ready_dates_by_batch: Mapping[str, Optional[str]],
    ledger_changes_by_op: Mapping[int, Mapping[str, Any]],
    cycles: Collection[int],
    seed_op_ids: AbstractSet[int],
    evaluate_capacity: bool,
) -> List[PfChainRow]:
    """排产检查任务行的链路行（``pf_chain``），按任务行顺序；仅在要算产能概览或存在带前道的固定/暂停后道且存在内核要按
    日历正向推进的自制行（含零工时点，``pf_ops`` 是与任务行逐行对齐的工序表行，固定完工取处置、合并外协派生周期 ``cycles``
    与保留种子 ``seed_op_ids``）时，才让帧从排产起点按日历推算（续用检查无固定后道时免读 5 张日历表）。暂停余段的余段数量
    与放行时刻直接取它的处置（``ledger_changes_by_op``）。"""
    ready_check = settings["ready_check"]
    ready_by_batch = _batch_ready_days(checks, ready_check, ready_dates_by_batch.items())
    result = []
    for row in rows:
        op = ops_by_id[row["op_id"]]
        batch = batches_by_id[row["batch_id"]]
        changes = ledger_changes_by_op.get(row["op_id"])
        pause = changes if changes is not None and changes["disposition_kind"] == "paused" else None
        ready, material = _row_ready_dates(checks, ready_check, ready_by_batch, row["batch_id"], row)
        result.append(
            frame.chain_row(
                row,
                external=row["source"] == "external",
                op_type_id=op["op_type_id"],
                machine_id=op["machine_id"],
                operator_id=op["operator_id"],
                urgent=batch["priority"] in RUSH_BATCH_PRIORITIES,
                slot_work_us=slot_standard_us(
                    checks,
                    op,
                    batch_quantity=batch["quantity"],
                    paused_quantity=None if pause is None else pause["slot_quantity"],
                )
                if occupies_slot(row["source"], row)
                else 0,
                release_us=datetime_to_us(
                    _own_release(
                        start,
                        ready,
                        material,
                        None if pause is None else pause["pause_release_at"],
                    )
                ),
                ext_cycle_us=_external_cycle_us(checks, op) if row["source"] == "external" else 0,
                ready_day=_epoch_day(ready),
                material_day=_epoch_day(material),
            )
        )
    fixed = _evaluate_fixed(rows, ledger_changes_by_op=ledger_changes_by_op, cycles=cycles, seed_op_ids=seed_op_ids)
    has_fixed_start = evaluate_capacity or any(
        bool(pf_op.predecessors)
        and (
            fixed[i]
            or (
                (changes := ledger_changes_by_op.get(row["op_id"])) is not None
                and changes["disposition_kind"] == "paused"
            )
        )
        for i, (pf_op, row) in enumerate(zip(pf_ops, rows))
    )
    if has_fixed_start and _has_reachable_internal_candidate(
        pf_ops,
        rows,
        external=[row["source"] == "external" for row in rows],
        fixed=fixed,
        auto_assign=settings["missing_resource_policy"] == "auto_assign",
    ):
        frame.forward_from(datetime_to_us(start))
    return result


def diagnose_skipped_window_hard_reasons(business: PreparedBusinessInput) -> Dict[int, str]:
    """Worker 零行拒绝与 partial 候选写侧共用的未入求解窗口跳过工序硬因诊断器，诊断一次排产的业务准备 ``business``。

    与排产检查的产能概览共用内核的同一条链路推进：只对存在 ``ready_after_window`` / ``material_after_window``
    跳过工序的批次发一帧 ``PreflightModeDiagnoseSkipped``，统一核验静态资源池、范围外未证占用、串行/合并外协组固定
    后道冲突与 3660 天视界内真实可用班段；没有这样的批次不发帧，也不求整图固定边界（``business.fixed_bounds``）。
    """
    settings, dispositions = business.settings, business.dispositions
    auto_assign = settings["missing_resource_policy"] == "auto_assign"
    allowed_non_hard = _allowed_skip_codes(auto_assign)
    target_batch_ids = {
        row["batch_id"]
        for row in dispositions
        if row["status"] == "skipped"
        and (codes := {item["code"] for item in row["issues"]})
        and (codes & _WINDOW_SKIP_CODES)
        and (codes <= allowed_non_hard)
    }
    if not target_batch_ids:
        return {}

    facts, batches, topology, start = business.facts, business.batches, business.topology, business.start
    guard = business.execution_guard
    unproven_machines, unproven_operators = guard.unproven_machine_ids, guard.unproven_operator_ids
    fixed_bounds = business.fixed_bounds
    target_rows = [row for row in dispositions if row["batch_id"] in target_batch_ids]
    op_by_id = {op.id: op for op in business.operations}
    target_ops = [op_by_id[row["op_id"]] for row in target_rows]
    seed_by_op = {seed["op_id"]: seed for seed in business.seeds.seed_results}
    checks = facts.checks()
    frame = PreflightFrame(
        wire_codec.PREFLIGHT_MODE_DIAGNOSE_SKIPPED,
        checks.catalogs,
        machines={*(op.machine_id for op in target_ops if op.machine_id is not None), *unproven_machines},
        operators={*(op.operator_id for op in target_ops if op.operator_id is not None), *unproven_operators},
        work_types={op.op_type_id for op in target_ops if op.op_type_id is not None},
    )
    raw_ops = facts.capture.index("BatchOperations", "id")
    index_by_ref = {row["operation_ref"]: idx for idx, row in enumerate(target_rows)}
    ready_check = settings["ready_check"]
    ready_by_batch = _batch_ready_days(
        checks,
        ready_check,
        ((batch_id, batches[batch_id].ready_date) for batch_id in target_batch_ids),
    )
    pf_ops, chain, fixed = [], [], []
    for row, op in zip(target_rows, target_ops):
        batch = batches[op.batch_id]
        group = topology.group_by_op_id.get(op.id)
        pause = guard.execution_facts[op.id] if op.id in guard.execution_paused_op_ids else None
        pf_ops.append(
            PfOp(
                op.id,
                row["sequence"],
                row["operation_ref"],
                op.batch_id,
                group,
                tuple(index_by_ref[ref] for ref in row["predecessor_refs"]),
            )
        )
        chain.append(
            frame.chain_row(
                row,
                external=op.source == "external",
                op_type_id=op.op_type_id,
                machine_id=op.machine_id,
                operator_id=op.operator_id,
                urgent=batch.priority in RUSH_BATCH_PRIORITIES,
                slot_work_us=slot_standard_us(
                    checks,
                    raw_ops[op.id],
                    batch_quantity=batch.quantity,
                    paused_quantity=None if pause is None else pause.slot_quantity,
                )
                if occupies_slot(op.source, row)
                else 0,
                release_us=datetime_to_us(
                    _own_release(
                        start,
                        *_row_ready_dates(checks, ready_check, ready_by_batch, op.batch_id, row),
                        None if pause is None else pause.pause_release_at,
                    )
                ),
                ext_cycle_us=_external_cycle_us(checks, raw_ops[op.id]) if op.source == "external" else 0,
            )
        )
        seed = seed_by_op.get(op.id)
        fixed_rel, finish_by = fixed_bounds.fixed_window(op.id, group=group)
        fixed.append(
            PfFixedRow(
                *_optional_us(None if seed is None else seed["end_time"]),
                *_optional_us(fixed_rel),
                *_optional_us(finish_by),
            )
        )
    start_us = datetime_to_us(start)
    if _has_reachable_internal_candidate(
        pf_ops,
        target_rows,
        external=[op.source == "external" for op in target_ops],
        fixed=[window.seeded for window in fixed],
        auto_assign=auto_assign,
    ):
        frame.forward_from(start_us)
    response = frame.run(
        facts,
        checks,
        window_start_us=start_us,
        auto_assign=auto_assign,
        **op_fields(pf_ops),
        pf_chain=chain,
        pf_fixed=fixed,
        **frame.unproven_fields(unproven_machines, unproven_operators),
    )
    return {target_rows[item.row_idx]["op_id"]: _HARD_REASONS[item.reason] for item in response.hard_reasons}


def _date_text(has_day: bool, day: int) -> Optional[str]:
    return epoch_date(day).isoformat() if has_day else None


def preflight_capacity_overview(
    response: Optional[PreflightResponse],
    *,
    frame: PreflightFrame,
    catalogs: Mapping[str, Mapping[str, Any]],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """排产检查那一帧算出的有界名义产能（``Cap*``）复原成概览与提醒；``response`` 为 None 时日期范围超出
    ``MAX_CALENDAR_DATES``（``capacity_evaluable``），不算概览。"""
    if response is None:
        return {"evaluated": False}, []
    latest_ready_str = _date_text(response.cap_has_latest_ready, response.cap_latest_ready_day)
    recommended_end_date = _date_text(response.cap_has_recommended, response.cap_recommended_day)
    serial_min_end = _date_text(response.cap_has_serial_min_end, response.cap_serial_min_end_day)
    bottleneck_name = (
        catalogs["op_type"][frame.work_type_key(response.cap_bottleneck_work_type)]["name"]
        if response.cap_has_bottleneck
        else None
    )
    overview: Dict[str, Any] = {
        "evaluated": True,
        "sufficient": response.cap_sufficient,
        "required_internal_hours": rounded_hours(response.cap_demand_us, ndigits=2),
        "nominal_window_supply_hours": rounded_scaled_hours(
            (response.cap_supply_hi << 64) | response.cap_supply_lo, ndigits=2
        ),
        "max_external_chain_days": rounded_days(response.cap_max_ext_us, ndigits=2),
        "latest_known_ready_date": latest_ready_str,
        "bottleneck_op_type_name": bottleneck_name,
        "recommended_end_date": recommended_end_date,
    }
    if response.cap_sufficient:
        return overview, []
    has_fixed_conflict, has_unprovable_chain = response.cap_fixed_conflict, response.cap_unprovable
    capacity_short, ext_short = response.cap_capacity_short, response.cap_ext_short
    has_healthy_window_short = capacity_short or response.cap_serial_short or response.cap_ready_short
    parts = []
    if has_fixed_conflict:
        parts.append("存在待排前道按班表推算最早完工晚于同批固定后道开工时间，延长结束日期无法解决")
    if has_unprovable_chain:
        parts.append("部分待排自制工序在所选日期的班表里没有可用工作时段，延长结束日期无法解决")
    if capacity_short:
        parts.append(
            f"待排自制工时约 {overview['required_internal_hours']:g} 小时，"
            f"所选日期内总班表工时约 {overview['nominal_window_supply_hours']:g} 小时"
        )
        if bottleneck_name:
            parts.append(f"主要瓶颈工种为「{bottleneck_name}」")
    if ext_short:
        parts.append(f"最长外协链需 {overview['max_external_chain_days']:g} 天")
    if response.cap_ready_short and latest_ready_str:
        parts.append(f"已知最晚到料或齐套日期为 {latest_ready_str}")
    if response.cap_serial_short and serial_min_end is not None and not ext_short:
        parts.append(f"按工序前后顺序与班表推算最早需至 {serial_min_end} 完工")
    detail = "；".join(parts)
    if recommended_end_date is not None:
        if has_unprovable_chain or has_fixed_conflict:
            msg = (
                f"{detail}。建议将结束日期延长至 {recommended_end_date} 以安排其余可排批次；"
                "受无有效班段或固定后道限制的批次需另行调整班表、资源或现场报工。"
            )
        else:
            msg = f"{detail}。建议将结束日期延长至 {recommended_end_date} 后重新检查。"
    elif (has_fixed_conflict or has_unprovable_chain) and not has_healthy_window_short:
        if has_unprovable_chain and not has_fixed_conflict:
            msg = f"{detail}。请到班表或资源设置核对对应人员班次后重新检查。"
        else:
            msg = f"{detail}。请到现场核对报工或调整班表、排产开始日期及保留约束后重新检查。"
    else:
        msg = f"{detail}。当前日期范围可能排不齐全部工序，建议适当延长结束日期或分批排产。"
    return overview, [issue("capacity_window_insufficient", msg)]
