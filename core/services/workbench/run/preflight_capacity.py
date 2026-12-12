"""Read-only bounded nominal capacity overview and shared expandable-window diagnostics."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, cast

from core.algorithm_contracts.material_release import (
    FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
    bound_violation_code,
)
from core.algorithm_runtime.operation_effort import standard_work_hours
from core.models.batch import RUSH_BATCH_PRIORITIES
from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME, build_supernode_topology
from core.models.target_quantity import target_quantity
from core.models.workbench_preflight import RunDates, issue
from core.services.capacity.plan_calendar_limits import MAX_CALENDAR_DATES
from core.services.scheduler.calendar.engine import (
    PRIORITY_NORMAL_BIT,
    PRIORITY_URGENT_BIT,
    CalendarEngine,
    OpDaySegments,
    advance_effective_hours_bounded,
)
from core.services.scheduler.run.fixed_topology import RetentionFixedBounds
from core.services.workbench.facts.run_input_rows import assignable_resource_ids

from .input_execution import OUTSIDE_OCCUPANCY_EXHAUSTED, ProvenAutoPairChecker

_ONE_MICROSECOND = timedelta(microseconds=1)
_MICROSECONDS_PER_HOUR = 3_600_000_000
_WINDOW_SKIP_CODES = frozenset({"ready_after_window", "material_after_window"})
_RESOURCE_GAP_CODES = frozenset(
    {"machine_missing", "operator_missing", "operator_skill_missing", "machine_authorization_missing"}
)
_NORMAL_BIT = PRIORITY_NORMAL_BIT
_URGENT_BIT = PRIORITY_URGENT_BIT
_EPS = 1e-9

_OpDaySegments = OpDaySegments
_EdgesByOperator = Dict[str, Tuple[Tuple[str, int], ...]]
_ComboKey = Tuple[str, Optional[str], Optional[str]]


@dataclass(frozen=True)
class _ChainOpSpec:
    op_id: int
    source: str
    op_type_id: str
    machine_id: Optional[str]
    operator_id: Optional[str]
    req_hours: float
    priority_bit: int
    own_release: datetime


@dataclass(frozen=True)
class _ChainEvaluation:
    healthy_refs: FrozenSet[str]
    fixed_conflict_refs: FrozenSet[str]
    unprovable_refs: FrozenSet[str]
    hard_reason_by_op: Dict[int, str]
    planned_combo_by_ref: Dict[str, Optional[_ComboKey]]
    internal_hours_by_ref: Dict[str, float]
    max_ext_days: float
    ext_min_end_day: Optional[date]
    serial_min_end_day: Optional[date]
    checker: Optional[ProvenAutoPairChecker]
    calendar: Optional[CalendarEngine]


def _effort_hours_for(
    *,
    source: str,
    piece_id: Optional[str],
    setup_hours: Any,
    unit_hours: Any,
    batch_quantity: Any,
    row: Mapping[str, Any],
) -> float:
    """复用排产唯一工时公式 ``standard_work_hours``（暂停余段取 ``slot_quantity``，其余取目标数量）。"""
    if source != "internal" or row["status"] in ("protected", "blocked"):
        return 0.0
    if row.get("execution_disposition") == "paused":
        qty = int(row["slot_quantity"])
    else:
        _, target = target_quantity(piece_id, batch_quantity)
        assert target is not None
        qty = int(target)
    return standard_work_hours(setup_hours, unit_hours, qty)[2]


def _own_release(
    *,
    start: datetime,
    ready_check: bool,
    ready_day: Optional[str],
    row: Mapping[str, Any],
) -> datetime:
    lower = start
    if ready_check:
        if ready_day is not None:
            ready_dt = datetime.combine(date.fromisoformat(ready_day), time.min)
            if ready_dt > lower:
                lower = ready_dt
        mat_day = row["material_ready_date"]
        if mat_day is not None:
            mat_dt = datetime.combine(date.fromisoformat(mat_day), time.min)
            if mat_dt > lower:
                lower = mat_dt
    exec_release = row.get("execution_release_at")
    if exec_release is not None:
        rel_dt = datetime.fromisoformat(exec_release)
        if rel_dt > lower:
            lower = rel_dt
    return lower


def _group_edges_by_operator(edge_masks: Mapping[Tuple[str, str], int]) -> _EdgesByOperator:
    grouped: Dict[str, List[Tuple[str, int]]] = defaultdict(list)
    for (mid, oid), mask in edge_masks.items():
        grouped[oid].append((mid, mask))
    return {oid: tuple(items) for oid, items in grouped.items()}


def _day_bucket_supply(
    edges_by_op: _EdgesByOperator,
    day: date,
    calendar: CalendarEngine,
) -> float:
    """将自然日切为人员效率与优先级许可恒定的半开小段 I，计算该需求桶的名义标准小时供给上界。"""
    active_ops: List[Tuple[_OpDaySegments, Tuple[Tuple[str, int], ...]]] = []
    points_set: Set[datetime] = set()
    for oid, op_edges in edges_by_op.items():
        segs = calendar.day_segments(day, oid)
        if not segs:
            continue
        active_ops.append((segs, op_edges))
        for start, end, _eff, _bits in segs:
            points_set.add(start)
            points_set.add(end)
    if not active_ops:
        return 0.0

    points = sorted(points_set)
    cursors = [0] * len(active_ops)
    supply = 0.0
    for idx in range(len(points) - 1):
        t0 = points[idx]
        t1 = points[idx + 1]
        machine_max: Dict[str, float] = {}
        op_eff_sum = 0.0
        for op_i, (segs, op_edges) in enumerate(active_ops):
            cursor = cursors[op_i]
            seg_count = len(segs)
            while cursor < seg_count and segs[cursor][1] <= t0:
                cursor += 1
            cursors[op_i] = cursor
            if cursor >= seg_count:
                continue
            start, end, eff, avail_bits = segs[cursor]
            if start > t0 or end < t1:
                continue
            op_used = False
            for mid, req_bits in op_edges:
                if avail_bits & req_bits:
                    op_used = True
                    prev = machine_max.get(mid)
                    if prev is None or eff > prev:
                        machine_max[mid] = eff
            if op_used:
                op_eff_sum += eff
        if machine_max:
            dur_hours = ((t1 - t0) // _ONE_MICROSECOND) / _MICROSECONDS_PER_HOUR
            supply += dur_hours * min(sum(machine_max.values()), op_eff_sum)
    return supply


def _earliest_internal_slot_bounded(
    lower: datetime,
    req_hours: float,
    *,
    priority_bit: int,
    candidates: Tuple[str, ...],
    calendar: CalendarEngine,
    max_day: date,
    finish_by: Optional[datetime],
) -> Tuple[Optional[datetime], Optional[str]]:
    """在统一日期预算 ``max_day`` 与固定后道上界 ``finish_by`` 内对候选人员求最早完工时刻。

    返回 ``(best_finish, failure_kind)``：
    - 找到任意合法人员槽：``(best_finish, None)``，且必然满足 ``best_finish <= finish_by``；
    - 无可用槽且至少一名候选遇到真实工作班段越过 ``finish_by``：``(None, FIXED_SUCCESSOR_DEADLINE_EXCEEDED)``；
    - 全部候选在视界内均无足够真实工作班段：``(None, CALENDAR_NO_WORKING_TIME)``。
    """
    best_finish: Optional[datetime] = None
    saw_deadline = False
    for oid in candidates:
        search_cap = finish_by
        if best_finish is not None and (search_cap is None or best_finish < search_cap):
            search_cap = best_finish
        _slot_start, slot_end, stop_reason = advance_effective_hours_bounded(
            lower,
            req_hours,
            priority_bit=priority_bit,
            calendar=calendar,
            operator_id=oid,
            max_day=max_day,
            finish_by=search_cap,
        )
        if stop_reason is None:
            resolved_end = cast(datetime, slot_end)
            if best_finish is None or resolved_end < best_finish:
                best_finish = resolved_end
        elif stop_reason == "deadline_exceeded":
            saw_deadline = True
    if best_finish is not None:
        return best_finish, None
    if saw_deadline:
        return None, FIXED_SUCCESSOR_DEADLINE_EXCEEDED
    return None, CALENDAR_NO_WORKING_TIME


def _evaluate_chain_schedulability(
    *,
    facts: Any,
    rows: Sequence[Mapping[str, Any]],
    specs_by_ref: Mapping[str, _ChainOpSpec],
    groups: Mapping[int, Any],
    fixed_op_ids: AbstractSet[int],
    fixed_finish_by_ref: Mapping[str, datetime],
    fixed_release_by_ref: Mapping[str, datetime],
    fixed_successor_by_ref: Mapping[str, datetime],
    settings: Mapping[str, Any],
    pair_checker: Optional[ProvenAutoPairChecker],
    unproven_machines: FrozenSet[str],
    unproven_operators: FrozenSet[str],
    max_probe_day: date,
    end_dt_exclusive: datetime,
    checks: Any,
    raw_op_by_id: Mapping[int, Mapping[str, Any]],
) -> _ChainEvaluation:
    """前检产能估算与 Worker 跳过硬因诊断共用的唯一链路拓扑推进内核。

    1. 沿共享 ``build_supernode_topology`` 超节点拓扑序做静态资格定型（``ProvenAutoPairChecker.resolve``）；
    2. 按需一次投影日历班段缓存，沿串行前序与合并外协超节点传播真实最早完工下界；
    3. 无论是否有固定后道 ``finish_by``，均核验 ``MAX_CALENDAR_DATES`` 视界内真实可用班段；
    4. 固定后道冲突与无班段不可证仅隔离于受影响链及合并外协超节点，不污染独立健康链。
    """
    movable_groups = {
        row["op_id"]: groups[row["op_id"]]
        for row in rows
        if specs_by_ref[row["operation_ref"]].source == "external"
        and row["op_id"] in groups
        and row["op_id"] not in fixed_op_ids
        and row["status"] not in ("protected", "blocked")
    }
    topo = build_supernode_topology(rows, movable_group_by_op_id=movable_groups)

    auto_assign = settings["missing_resource_policy"] == "auto_assign"
    allowed_skip_codes = (
        _WINDOW_SKIP_CODES | {"predecessor_excluded"} | (_RESOURCE_GAP_CODES if auto_assign else frozenset())
    )

    candidate_internal_types = frozenset(
        spec.op_type_id
        for row in rows
        for spec in (specs_by_ref[row["operation_ref"]],)
        if spec.source == "internal"
        and spec.op_id not in fixed_op_ids
        and row["status"] not in ("protected", "blocked")
    )
    checker: Optional[ProvenAutoPairChecker] = None
    if candidate_internal_types:
        checker = (
            pair_checker
            if pair_checker is not None
            else ProvenAutoPairChecker(facts.capture.resource_facts(), required_op_type_ids=candidate_internal_types)
        )

    planned_combo_by_ref: Dict[str, Optional[_ComboKey]] = {}
    hard_reason_by_op: Dict[int, str] = {}
    all_operators: Set[str] = set()

    def _row_self_eligible(row: Mapping[str, Any]) -> Tuple[bool, Optional[_ComboKey]]:
        spec = specs_by_ref[row["operation_ref"]]
        if spec.op_id in fixed_op_ids:
            return False, None
        status = row["status"]
        if status in ("protected", "blocked"):
            return False, None
        codes = {item["code"] for item in row["issues"]}
        if status == "skipped":
            if not (codes & (_WINDOW_SKIP_CODES | {"predecessor_excluded"})) or not (codes <= allowed_skip_codes):
                return False, None
        if spec.source != "internal":
            return True, None
        eff_machine, eff_operator = assignable_resource_ids(spec.machine_id, spec.operator_id, codes)
        if (eff_machine is not None and eff_machine in unproven_machines) or (
            eff_operator is not None and eff_operator in unproven_operators
        ):
            hard_reason_by_op[spec.op_id] = "execution_resource_interval_unknown"
            return False, None
        assert checker is not None
        _edges, operators, diag = checker.resolve(
            spec.op_type_id,
            machine_id=eff_machine,
            operator_id=eff_operator,
            excluded_machines=unproven_machines,
            excluded_operators=unproven_operators,
        )
        if diag is not None:
            hard_reason_by_op[spec.op_id] = (
                "execution_resource_interval_unknown" if diag == OUTSIDE_OCCUPANCY_EXHAUSTED else diag
            )
            return False, None
        all_operators.update(operators)
        return True, (spec.op_type_id, eff_machine, eff_operator)

    for key in topo.topo_nodes:
        members = topo.node_members[key]
        outside_preds = topo.outside_preds_by_node[key]
        if not all(pred in planned_combo_by_ref or pred in fixed_finish_by_ref for pred in outside_preds):
            continue
        if key[0] == "group":
            if all(_row_self_eligible(m)[0] for m in members):
                for m in members:
                    planned_combo_by_ref[m["operation_ref"]] = None
        else:
            row = members[0]
            ok, combo_key = _row_self_eligible(row)
            if ok:
                planned_combo_by_ref[row["operation_ref"]] = combo_key

    # 空范围、纯外协或零有效自制候选人员时跳过全局班表读取。
    calendar: Optional[CalendarEngine] = facts.calendar(frozenset(all_operators)) if all_operators else None

    earliest_finish: Dict[str, datetime] = {}
    ext_chain_days: Dict[str, float] = {}
    fixed_conflict_refs: Set[str] = set()
    unprovable_refs: Set[str] = set()
    healthy_refs: Set[str] = set()
    internal_hours_by_ref: Dict[str, float] = {}
    max_ext_days = 0.0
    ext_min_end_day: Optional[date] = None
    serial_min_end_day: Optional[date] = None

    def _record_finish_day(day: date, *, is_external: bool) -> None:
        nonlocal ext_min_end_day, serial_min_end_day
        if serial_min_end_day is None or day > serial_min_end_day:
            serial_min_end_day = day
        if is_external and (ext_min_end_day is None or day > ext_min_end_day):
            ext_min_end_day = day

    for key in topo.topo_nodes:
        members = topo.node_members[key]
        outside_preds = topo.outside_preds_by_node[key]
        if key[0] == "group":
            if members[0]["operation_ref"] not in planned_combo_by_ref:
                continue
            if any(pred in fixed_conflict_refs for pred in outside_preds):
                for m in members:
                    fixed_conflict_refs.add(m["operation_ref"])
                continue
            if any(pred in unprovable_refs for pred in outside_preds):
                for m in members:
                    unprovable_refs.add(m["operation_ref"])
                continue
            lower = max(specs_by_ref[m["operation_ref"]].own_release for m in members)
            for m in members:
                fixed_rel = fixed_release_by_ref.get(m["operation_ref"])
                if fixed_rel is not None and fixed_rel > lower:
                    lower = fixed_rel
            pred_ext_days = 0.0
            for pred_ref in outside_preds:
                cand_finish = earliest_finish.get(pred_ref)
                if cand_finish is not None and cand_finish > lower:
                    lower = cand_finish
                pred_days = ext_chain_days.get(pred_ref, 0.0)
                if pred_days > pred_ext_days:
                    pred_ext_days = pred_days
            ext_days = float(checks.external_days(raw_op_by_id[members[0]["op_id"]]))
            finish_dt = lower + timedelta(days=ext_days)
            group_bounds = [
                fixed_successor_by_ref[m["operation_ref"]]
                for m in members
                if m["operation_ref"] in fixed_successor_by_ref
            ]
            finish_by = min(group_bounds) if group_bounds else None
            if (
                bound_violation_code(lower, finish_dt, end_dt_exclusive=end_dt_exclusive, finish_by=finish_by)
                == FIXED_SUCCESSOR_DEADLINE_EXCEEDED
            ):
                for m in members:
                    fixed_conflict_refs.add(m["operation_ref"])
                    hard_reason_by_op[m["op_id"]] = FIXED_SUCCESSOR_DEADLINE_EXCEEDED
                continue
            chain_total = pred_ext_days + ext_days
            if chain_total > max_ext_days:
                max_ext_days = chain_total
            _record_finish_day((finish_dt - _ONE_MICROSECOND).date(), is_external=True)
            for m in members:
                op_ref = m["operation_ref"]
                healthy_refs.add(op_ref)
                earliest_finish[op_ref] = finish_dt
                ext_chain_days[op_ref] = chain_total
        else:
            row = members[0]
            op_ref = row["operation_ref"]
            op_id = row["op_id"]
            pred_ext_days = max((ext_chain_days.get(pred_ref, 0.0) for pred_ref in outside_preds), default=0.0)
            fixed_end = fixed_finish_by_ref.get(op_ref)
            if fixed_end is not None:
                earliest_finish[op_ref] = fixed_end
                ext_chain_days[op_ref] = pred_ext_days
                continue
            if op_ref not in planned_combo_by_ref:
                continue
            if any(pred in fixed_conflict_refs for pred in outside_preds):
                fixed_conflict_refs.add(op_ref)
                continue
            if any(pred in unprovable_refs for pred in outside_preds):
                unprovable_refs.add(op_ref)
                continue
            spec = specs_by_ref[op_ref]
            lower = spec.own_release
            fixed_rel = fixed_release_by_ref.get(op_ref)
            if fixed_rel is not None and fixed_rel > lower:
                lower = fixed_rel
            for pred_ref in outside_preds:
                cand_finish = earliest_finish.get(pred_ref)
                if cand_finish is not None and cand_finish > lower:
                    lower = cand_finish
            finish_by = fixed_successor_by_ref.get(op_ref)
            if spec.source != "internal":
                ext_days = float(checks.external_days(raw_op_by_id[op_id]))
                finish_dt = lower + timedelta(days=ext_days)
                if (
                    bound_violation_code(lower, finish_dt, end_dt_exclusive=end_dt_exclusive, finish_by=finish_by)
                    == FIXED_SUCCESSOR_DEADLINE_EXCEEDED
                ):
                    fixed_conflict_refs.add(op_ref)
                    hard_reason_by_op[op_id] = FIXED_SUCCESSOR_DEADLINE_EXCEEDED
                    continue
                healthy_refs.add(op_ref)
                earliest_finish[op_ref] = finish_dt
                chain_total = pred_ext_days + ext_days
                ext_chain_days[op_ref] = chain_total
                if chain_total > max_ext_days:
                    max_ext_days = chain_total
                _record_finish_day((finish_dt - _ONE_MICROSECOND).date(), is_external=True)
            else:
                combo_key = planned_combo_by_ref[op_ref]
                assert combo_key is not None and checker is not None and calendar is not None
                _edges, candidates, _diag = checker.resolve(
                    combo_key[0],
                    machine_id=combo_key[1],
                    operator_id=combo_key[2],
                    excluded_machines=unproven_machines,
                    excluded_operators=unproven_operators,
                )
                slot_end, failure_kind = _earliest_internal_slot_bounded(
                    lower,
                    spec.req_hours,
                    priority_bit=spec.priority_bit,
                    candidates=candidates,
                    calendar=calendar,
                    max_day=max_probe_day,
                    finish_by=finish_by,
                )
                if failure_kind == FIXED_SUCCESSOR_DEADLINE_EXCEEDED:
                    fixed_conflict_refs.add(op_ref)
                    hard_reason_by_op[op_id] = FIXED_SUCCESSOR_DEADLINE_EXCEEDED
                    continue
                if slot_end is None:
                    unprovable_refs.add(op_ref)
                    hard_reason_by_op[op_id] = CALENDAR_NO_WORKING_TIME
                    continue
                healthy_refs.add(op_ref)
                internal_hours_by_ref[op_ref] = spec.req_hours
                earliest_finish[op_ref] = slot_end
                ext_chain_days[op_ref] = pred_ext_days
                finish_day = (slot_end - _ONE_MICROSECOND).date() if spec.req_hours > 0.0 else slot_end.date()
                _record_finish_day(finish_day, is_external=False)

    return _ChainEvaluation(
        healthy_refs=frozenset(healthy_refs),
        fixed_conflict_refs=frozenset(fixed_conflict_refs),
        unprovable_refs=frozenset(unprovable_refs),
        hard_reason_by_op=hard_reason_by_op,
        planned_combo_by_ref=planned_combo_by_ref,
        internal_hours_by_ref=internal_hours_by_ref,
        max_ext_days=max_ext_days,
        ext_min_end_day=ext_min_end_day,
        serial_min_end_day=serial_min_end_day,
        checker=checker,
        calendar=calendar,
    )


def diagnose_skipped_window_hard_reasons(
    *,
    settings: Mapping[str, Any],
    facts: Any,
    batches: Mapping[str, Any],
    operations: Sequence[Any],
    dispositions: Sequence[Mapping[str, Any]],
    topology: Any,
    seed_results: Sequence[Mapping[str, Any]],
    unproven_machines: FrozenSet[str],
    unproven_operators: FrozenSet[str],
    start: datetime,
    end_date: date,
    fixed_bounds: RetentionFixedBounds,
) -> Dict[int, str]:
    """Worker 零行拒绝与 partial 候选写侧共用的未入求解窗口跳过工序硬因诊断器。

    与前检容量核算共用唯一 ``_evaluate_chain_schedulability`` 链路推进内核：
    仅对存在 ``ready_after_window`` / ``material_after_window`` 跳过工序的批次执行超节点拓扑推进，
    统一核验静态资源池、范围外未证占用、串行/合并外协组固定后道冲突与 3660 天视界内真实可用班段。
    """
    auto_assign = settings["missing_resource_policy"] == "auto_assign"
    allowed_non_hard = (
        _WINDOW_SKIP_CODES | {"predecessor_excluded"} | (_RESOURCE_GAP_CODES if auto_assign else frozenset())
    )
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

    target_rows = [row for row in dispositions if row["batch_id"] in target_batch_ids]
    op_by_id = {op.id: op for op in operations}
    seed_by_op = {seed["op_id"]: seed for seed in seed_results}

    ready_check = settings["ready_check"]
    specs_by_ref: Dict[str, _ChainOpSpec] = {}
    fixed_finish_by_ref: Dict[str, datetime] = {}
    fixed_release_by_ref: Dict[str, datetime] = {}
    fixed_successor_by_ref: Dict[str, datetime] = {}
    for row in target_rows:
        op_id = row["op_id"]
        op_ref = row["operation_ref"]
        op = op_by_id[op_id]
        batch = batches[op.batch_id]
        specs_by_ref[op_ref] = _ChainOpSpec(
            op_id=op_id,
            source=op.source,
            op_type_id=op.op_type_id or "",
            machine_id=op.machine_id,
            operator_id=op.operator_id,
            req_hours=_effort_hours_for(
                source=op.source,
                piece_id=op.piece_id,
                setup_hours=op.setup_hours,
                unit_hours=op.unit_hours,
                batch_quantity=batch.quantity,
                row=row,
            ),
            priority_bit=_URGENT_BIT if batch.priority in RUSH_BATCH_PRIORITIES else _NORMAL_BIT,
            own_release=_own_release(
                start=start,
                ready_check=ready_check,
                ready_day=batch.ready_date,
                row=row,
            ),
        )
        seed = seed_by_op.get(op_id)
        if seed is not None:
            fixed_finish_by_ref[op_ref] = seed["end_time"]
        fixed_rel, finish_by = fixed_bounds.fixed_window(op_id, group=topology.group_by_op_id.get(op_id))
        if fixed_rel is not None:
            fixed_release_by_ref[op_ref] = fixed_rel
        if finish_by is not None:
            fixed_successor_by_ref[op_ref] = finish_by

    has_external = any(spec.source == "external" for spec in specs_by_ref.values())
    evaluation = _evaluate_chain_schedulability(
        facts=facts,
        rows=target_rows,
        specs_by_ref=specs_by_ref,
        groups=topology.group_by_op_id,
        fixed_op_ids=seed_by_op.keys(),
        fixed_finish_by_ref=fixed_finish_by_ref,
        fixed_release_by_ref=fixed_release_by_ref,
        fixed_successor_by_ref=fixed_successor_by_ref,
        settings=settings,
        pair_checker=None,
        unproven_machines=unproven_machines,
        unproven_operators=unproven_operators,
        max_probe_day=start.date() + timedelta(days=MAX_CALENDAR_DATES - 1),
        end_dt_exclusive=datetime.combine(end_date + timedelta(days=1), time.min),
        checks=facts.checks() if has_external else None,
        raw_op_by_id=facts.capture.index("BatchOperations", "id") if has_external else {},
    )
    return evaluation.hard_reason_by_op


def preflight_capacity_overview(
    *,
    facts: Any,
    dates: RunDates,
    batches: Sequence[Mapping[str, Any]],
    operations: Sequence[Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    checks: Any,
    marks: Mapping[int, Any],
    ready_dates_by_batch: Mapping[str, Tuple[Optional[str], bool]],
    settings: Mapping[str, Any],
    pair_checker: Optional[ProvenAutoPairChecker],
    unproven_machines: FrozenSet[str],
    unproven_operators: FrozenSet[str],
    fixed_finish_by_ref: Mapping[str, datetime],
    fixed_successor_by_ref: Mapping[str, datetime],
    groups: Mapping[int, Any],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """只读前检有界名义产能估算：与 Worker 跳过诊断共用唯一链路拓扑推进内核、工时、资格边与统一日期预算。"""
    start_day = dates.start.date()
    window_days = (dates.end_date - start_day).days + 1
    if window_days > MAX_CALENDAR_DATES:
        return {"evaluated": False}, []
    max_probe_day = start_day + timedelta(days=MAX_CALENDAR_DATES - 1)

    batch_by_id = {b["batch_id"]: b for b in batches}
    op_by_id = {op["id"]: op for op in operations}
    ready_check = settings["ready_check"]
    specs_by_ref: Dict[str, _ChainOpSpec] = {}
    for row in rows:
        op_id = row["op_id"]
        op_ref = row["operation_ref"]
        op = op_by_id[op_id]
        batch = batch_by_id[row["batch_id"]]
        ready_day, ready_invalid = ready_dates_by_batch[row["batch_id"]]
        specs_by_ref[op_ref] = _ChainOpSpec(
            op_id=op_id,
            source=row["source"],
            op_type_id=op["op_type_id"] or "",
            machine_id=op["machine_id"],
            operator_id=op["operator_id"],
            req_hours=_effort_hours_for(
                source=row["source"],
                piece_id=op["piece_id"],
                setup_hours=op["setup_hours"],
                unit_hours=op["unit_hours"],
                batch_quantity=batch["quantity"],
                row=row,
            ),
            priority_bit=_URGENT_BIT if batch["priority"] in RUSH_BATCH_PRIORITIES else _NORMAL_BIT,
            own_release=_own_release(
                start=dates.start,
                ready_check=ready_check,
                ready_day=None if ready_invalid else ready_day,
                row=row,
            ),
        )

    evaluation = _evaluate_chain_schedulability(
        facts=facts,
        rows=rows,
        specs_by_ref=specs_by_ref,
        groups=groups,
        fixed_op_ids=marks.keys(),
        fixed_finish_by_ref=fixed_finish_by_ref,
        fixed_release_by_ref={},
        fixed_successor_by_ref=fixed_successor_by_ref,
        settings=settings,
        pair_checker=pair_checker,
        unproven_machines=unproven_machines,
        unproven_operators=unproven_operators,
        max_probe_day=max_probe_day,
        end_dt_exclusive=dates.end_exclusive,
        checks=checks,
        raw_op_by_id=op_by_id,
    )

    healthy_refs = evaluation.healthy_refs
    fixed_conflict_refs = evaluation.fixed_conflict_refs
    unprovable_refs = evaluation.unprovable_refs
    planned_combo_by_ref = evaluation.planned_combo_by_ref
    internal_hours_by_ref = evaluation.internal_hours_by_ref
    max_ext_days = evaluation.max_ext_days
    ext_min_end_day = evaluation.ext_min_end_day
    serial_min_end_day = evaluation.serial_min_end_day
    checker = evaluation.checker
    calendar = evaluation.calendar

    start_iso = start_day.isoformat()
    latest_ready_str: Optional[str] = None
    if ready_check and healthy_refs:
        healthy_batch_ids = {row["batch_id"] for row in rows if row["operation_ref"] in healthy_refs}
        for batch_id in healthy_batch_ids:
            ready_day, ready_invalid = ready_dates_by_batch[batch_id]
            if not ready_invalid and ready_day is not None and ready_day > start_iso:
                if latest_ready_str is None or ready_day > latest_ready_str:
                    latest_ready_str = ready_day
        for row in rows:
            if row["operation_ref"] not in healthy_refs:
                continue
            release = row["material_ready_date"]
            if release is not None and release > start_iso:
                if latest_ready_str is None or release > latest_ready_str:
                    latest_ready_str = release

    # 阶段 3：仅汇总健康可扩窗链的自制工时，并按唯一键 k=(op_type_id, eff_machine, eff_operator) 折叠一次需求优先级掩码与资格边。
    demanded_types: Set[str] = set()
    total_demand = 0.0
    normal_demand = 0.0
    urgent_demand = 0.0
    type_total_demand: Dict[str, float] = defaultdict(float)
    type_normal_demand: Dict[str, float] = defaultdict(float)
    type_urgent_demand: Dict[str, float] = defaultdict(float)
    combo_demand_mask: Dict[_ComboKey, int] = defaultdict(int)

    for row in rows:
        op_ref = row["operation_ref"]
        if row["source"] != "internal" or op_ref not in healthy_refs:
            continue
        req_hours = internal_hours_by_ref[op_ref]
        if req_hours <= 0.0:
            continue
        spec = specs_by_ref[op_ref]
        tid = spec.op_type_id
        is_rush = spec.priority_bit == _URGENT_BIT
        demanded_types.add(tid)
        total_demand += req_hours
        type_total_demand[tid] += req_hours
        if is_rush:
            urgent_demand += req_hours
            type_urgent_demand[tid] += req_hours
        else:
            normal_demand += req_hours
            type_normal_demand[tid] += req_hours
        combo_key = planned_combo_by_ref[op_ref]
        assert combo_key is not None
        combo_demand_mask[combo_key] |= spec.priority_bit

    global_total_edges: Dict[Tuple[str, str], int] = defaultdict(int)
    global_normal_edges: Dict[Tuple[str, str], int] = {}
    global_urgent_edges: Dict[Tuple[str, str], int] = {}
    type_total_edges: Dict[str, Dict[Tuple[str, str], int]] = defaultdict(lambda: defaultdict(int))
    type_normal_edges: Dict[str, Dict[Tuple[str, str], int]] = defaultdict(dict)
    type_urgent_edges: Dict[str, Dict[Tuple[str, str], int]] = defaultdict(dict)

    if combo_demand_mask:
        assert checker is not None
        for combo_key, mask in combo_demand_mask.items():
            tid, eff_machine, eff_operator = combo_key
            edges, _operators, _diag = checker.resolve(
                tid,
                machine_id=eff_machine,
                operator_id=eff_operator,
                excluded_machines=unproven_machines,
                excluded_operators=unproven_operators,
            )
            t_total = type_total_edges[tid]
            has_normal = bool(mask & _NORMAL_BIT)
            has_urgent = bool(mask & _URGENT_BIT)
            for edge in edges:
                global_total_edges[edge] |= mask
                t_total[edge] |= mask
                if has_normal:
                    global_normal_edges[edge] = _NORMAL_BIT
                    type_normal_edges[tid][edge] = _NORMAL_BIT
                if has_urgent:
                    global_urgent_edges[edge] = _URGENT_BIT
                    type_urgent_edges[tid][edge] = _URGENT_BIT

    global_total_by_op = _group_edges_by_operator(global_total_edges)
    need_global_split = normal_demand > 0.0 and urgent_demand > 0.0
    global_normal_by_op = _group_edges_by_operator(global_normal_edges) if need_global_split else {}
    global_urgent_by_op = _group_edges_by_operator(global_urgent_edges) if need_global_split else {}

    type_total_by_op = {tid: _group_edges_by_operator(type_total_edges[tid]) for tid in demanded_types}
    need_type_split = {
        tid for tid in demanded_types if type_normal_demand[tid] > 0.0 and type_urgent_demand[tid] > 0.0
    }
    type_normal_by_op = {tid: _group_edges_by_operator(type_normal_edges[tid]) for tid in need_type_split}
    type_urgent_by_op = {tid: _group_edges_by_operator(type_urgent_edges[tid]) for tid in need_type_split}

    cum_global_total = 0.0
    cum_global_normal = 0.0
    cum_global_urgent = 0.0
    cum_type_total: Dict[str, float] = {tid: 0.0 for tid in demanded_types}
    cum_type_normal: Dict[str, float] = {tid: 0.0 for tid in need_type_split}
    cum_type_urgent: Dict[str, float] = {tid: 0.0 for tid in need_type_split}

    def _accumulate_day(day: date) -> None:
        nonlocal cum_global_total, cum_global_normal, cum_global_urgent
        assert calendar is not None
        cum_global_total += _day_bucket_supply(global_total_by_op, day, calendar)
        if need_global_split:
            cum_global_normal += _day_bucket_supply(global_normal_by_op, day, calendar)
            cum_global_urgent += _day_bucket_supply(global_urgent_by_op, day, calendar)
        for tid in demanded_types:
            cum_type_total[tid] += _day_bucket_supply(type_total_by_op[tid], day, calendar)
            if tid in need_type_split:
                cum_type_normal[tid] += _day_bucket_supply(type_normal_by_op[tid], day, calendar)
                cum_type_urgent[tid] += _day_bucket_supply(type_urgent_by_op[tid], day, calendar)

    def _capacity_met() -> bool:
        if total_demand <= 0.0:
            return True
        if cum_global_total + _EPS < total_demand:
            return False
        if need_global_split and (
            cum_global_normal + _EPS < normal_demand or cum_global_urgent + _EPS < urgent_demand
        ):
            return False
        for tid, demand in type_total_demand.items():
            if cum_type_total[tid] + _EPS < demand:
                return False
            if tid in need_type_split and (
                cum_type_normal[tid] + _EPS < type_normal_demand[tid]
                or cum_type_urgent[tid] + _EPS < type_urgent_demand[tid]
            ):
                return False
        return True

    if demanded_types:
        for offset in range(window_days):
            _accumulate_day(start_day + timedelta(days=offset))

    nominal_supply_hours = cum_global_total
    capacity_short = not _capacity_met()

    bottleneck_op_type_id: Optional[str] = None
    bottleneck_pressure = -1.0
    for tid, demand in type_total_demand.items():
        supply = cum_type_total[tid]
        pressure = float("inf") if supply <= 0.0 else demand / supply
        if tid in need_type_split:
            norm_supply = cum_type_normal[tid]
            norm_pressure = float("inf") if norm_supply <= 0.0 else type_normal_demand[tid] / norm_supply
            urg_supply = cum_type_urgent[tid]
            urg_pressure = float("inf") if urg_supply <= 0.0 else type_urgent_demand[tid] / urg_supply
            pressure = max(pressure, norm_pressure, urg_pressure)
        if pressure > bottleneck_pressure:
            bottleneck_pressure = pressure
            bottleneck_op_type_id = tid

    latest_ready_day = date.fromisoformat(latest_ready_str) if latest_ready_str is not None else None
    ext_short = ext_min_end_day is not None and ext_min_end_day > dates.end_date
    serial_short = serial_min_end_day is not None and serial_min_end_day > dates.end_date
    ready_short = latest_ready_day is not None and latest_ready_day > dates.end_date
    has_fixed_conflict = bool(fixed_conflict_refs)
    has_unprovable_chain = bool(unprovable_refs)
    has_healthy_window_short = capacity_short or serial_short or ready_short
    sufficient = not (has_healthy_window_short or has_unprovable_chain or has_fixed_conflict)

    recommended_end_date: Optional[str] = None
    if has_healthy_window_short:
        min_end_day = dates.end_date
        if serial_min_end_day is not None and serial_min_end_day > min_end_day:
            min_end_day = serial_min_end_day
        if latest_ready_day is not None and latest_ready_day > min_end_day:
            min_end_day = latest_ready_day
        if min_end_day <= max_probe_day:
            if not capacity_short:
                recommended_end_date = min_end_day.isoformat()
            else:
                cur_day = dates.end_date + timedelta(days=1)
                while cur_day <= max_probe_day:
                    _accumulate_day(cur_day)
                    if _capacity_met():
                        recommended_end_date = max(cur_day, min_end_day).isoformat()
                        break
                    cur_day += timedelta(days=1)

    bottleneck_name = (
        checks.catalogs["op_type"][bottleneck_op_type_id]["name"]
        if bottleneck_op_type_id is not None
        else None
    )

    overview: Dict[str, Any] = {
        "evaluated": True,
        "sufficient": sufficient,
        "required_internal_hours": round(total_demand, 2),
        "nominal_window_supply_hours": round(nominal_supply_hours, 2),
        "max_external_chain_days": round(max_ext_days, 2),
        "latest_known_ready_date": latest_ready_str,
        "bottleneck_op_type_name": bottleneck_name,
        "recommended_end_date": recommended_end_date,
    }
    warnings: List[Dict[str, Any]] = []
    if not sufficient:
        parts = []
        if has_fixed_conflict:
            parts.append("存在待排前道按班表推算最早完工晚于同批固定后道开工时间，延长结束日期无法解决")
        if has_unprovable_chain:
            parts.append("部分待排自制工序在当前班表视界内无可用班段，延长结束日期无法解决")
        if capacity_short:
            parts.append(
                f"待排自制工时约 {overview['required_internal_hours']:g} 小时，"
                f"当前日期范围名义班内供给上限约 {overview['nominal_window_supply_hours']:g} 小时"
            )
            if bottleneck_name:
                parts.append(f"主要瓶颈工种为「{bottleneck_name}」")
        if ext_short:
            parts.append(f"最长外协链需 {overview['max_external_chain_days']:g} 天")
        if ready_short and latest_ready_str:
            parts.append(f"已知最晚到料或齐套日期为 {latest_ready_str}")
        if serial_short and serial_min_end_day is not None and not ext_short:
            parts.append(f"按工序前后顺序与班表推算最早需至 {serial_min_end_day.isoformat()} 完工")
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
        warnings.append(issue("capacity_window_insufficient", msg))
    return overview, warnings
