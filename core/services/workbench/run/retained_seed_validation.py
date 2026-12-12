"""保留安排（钉死批次、不重排时段、A/B 底盘保留）的一处逐行约束复核。"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, NamedTuple, Optional, Tuple, cast

from core.algorithm_contracts.fixed_topology import reachable_top_two, select_other_group
from core.algorithm_runtime.operation_effort import internal_operation_effort
from core.errors import BusinessError
from core.models.operation_execution_scope import parse_operation_event_time
from core.models.target_quantity import target_quantity
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_preflight import issue, window_label
from core.services.scheduler.run.baseline_retention_seeds import (
    BASELINE_FILL_SEED_SOURCE,
    BATCH_PINNED_SEED_SOURCE,
)
from core.services.scheduler.run.schedule_input_builder import algo_operation
from core.services.scheduler.run.schedule_payload_contract import arrangement_row
from core.services.workbench.facts.archived_calendar import planned_machine_span
from core.services.workbench.facts.piece_scope import batch_piece_work
from core.services.workbench.facts.stored_algo_inputs import stored_batch, stored_batch_operation
from core.services.workbench.facts.table_cells import number_text
from core.services.workbench.facts.zero_duration import PointEventError, estimate_point_event

from .input_external import execution_row_groups
from .input_runtime import RuntimeResourceInputs, runtime_resource_inputs
from .schedule_row_constraints import (
    ArrangementProblem,
    arrangement_problem,
    calendar_duration_verdict,
    external_holds_resources,
)

if TYPE_CHECKING:
    from core.services.workbench.facts.preflight_checks import PreflightChecks

KEEP_MESSAGE = "排产会原样保留这个安排，排出的方案都不能采用。"
SOFT_KEEP_MESSAGE = "A 方案无法沿用这个原安排，其他方案可重新排这道工序。"
SHORTEN_HOLD_HINT = "到排产检查把不重排时段改短或不设"

# 设备人员资格问题逐项说清楚；工种、自制外协、供应商等工序资料问题合成一句。
_RESOURCE_REASONS = {
    "machine_missing": "设备已停用或不再做这个工种",
    "operator_missing": "人员已停用或不在岗",
    "operator_skill_missing": "人员没有这个工种的资格",
    "machine_authorization_missing": "人员没有这台设备的操作授权",
}


def format_held_time(value):
    return value.isoformat(sep=" ")


def _name(value):
    return value if value is not None else "（未填）"


class HeldSeedLabel:
    """一条保留安排在提示里的说法和出路（钉死批次 / 不重排时段 / 底盘保留共用）。"""

    def __init__(self, seed, window):
        self.seed = seed
        span = f"{format_held_time(seed['start_time'])} 至 {format_held_time(seed['end_time'])}"
        seed_source = seed["seed_source"]
        if seed_source == BATCH_PINNED_SEED_SOURCE:
            self.basis = "batch_pinned"
            self.text = f"这道工序在正式计划里排在 {span}，因所在批次已钉死保持原安排"
            self.release_hint = "先解除该批次钉死"
        elif seed_source == BASELINE_FILL_SEED_SOURCE:
            self.basis = "baseline_fill"
            self.text = f"这道工序在正式计划里排在 {span}，因沿用原计划保持原安排"
            self.release_hint = "改选其他方案"
        else:
            self.basis = "hold_window"
            self.text = f"这道工序在正式计划里排在 {span}，因不重排时段（{window_label(window)}）保持原安排"
            self.release_hint = SHORTEN_HOLD_HINT
        self.is_soft = self.basis == BASELINE_FILL_SEED_SOURCE
        self.keep_message = SOFT_KEEP_MESSAGE if self.is_soft else KEEP_MESSAGE
        self.downtime_message = (
            SOFT_KEEP_MESSAGE if self.is_soft else "保留的安排排产时原样保留、不会避开停机，排出的方案都不能采用。"
        )

    def action(self, fix):
        return f"请{fix}，或{self.release_hint}。"

    def calendar_unproven(self):
        """按现在的日历算不出这条保留安排的完工时间（班次里找不到可排时间或超出工时范围）。"""
        return issue(
            "locked_calendar_unproven",
            f"{self.text}，但按现在的工作日历或外协周期算不出这道工序的完工时间。"
            + self.keep_message
            + self.action("核对相关的工作日历、个人日历、班次或外协周期"),
        )


class _ValidationContext:
    def __init__(
        self, checks: PreflightChecks, calendar, downtimes: Optional[RuntimeResourceInputs], settings, batches, *, start
    ):
        self.checks, self.calendar, self.downtimes, self.settings = checks, calendar, downtimes, settings
        self.batches = {row["batch_id"]: row for row in batches}
        self.start = start


def _resource_problem(held: HeldSeedLabel, gaps):
    found = [item["code"] for item in gaps]
    reasons = [_RESOURCE_REASONS[code] for code in found if code in _RESOURCE_REASONS]
    if len(reasons) < len(found):
        reasons.append("这道工序的工种、自制外协或供应商资料和原安排对不上")
    seed = held.seed
    return issue(
        "locked_resource_invalid",
        f"{held.text}，用的是设备 {_name(seed['machine_id'])}、人员 {_name(seed['operator_id'])}，但"
        + "、".join(reasons)
        + "。"
        + held.keep_message
        + held.action("到资料总览核对设备、人员和工种"),
    )


def _release_problem(held: HeldSeedLabel, batch, problem: ArrangementProblem):
    if problem.code == "before_ready_date":
        return issue(
            "locked_before_ready_date",
            f"{held.text}，但这批的齐套日期是 {batch['ready_date']}，比原安排晚。"
            + held.keep_message
            + held.action("到批次管理核对齐套日期"),
        )
    day = problem.material_day
    late = f"本序物料要到 {day} 才到齐" if day else "本序物料还没到齐"
    return issue("locked_material_late", f"{held.text}，但{late}。" + held.keep_message + held.action("到批次管理核对物料到料"))


def _timing_problem(context: _ValidationContext, held: HeldSeedLabel, op, batch):
    seed = held.seed
    # 保留的原安排排产时原样保留、不会避开停机：计划占设备的正时长安排压上停机，硬保留阻断整轮、软底盘令 A 不可行；零工时点只核班次。
    span = planned_machine_span(seed["source"], seed["machine_id"], seed["start_time"], seed["end_time"], completed=False)
    assert context.downtimes is not None
    overlap = () if span is None else context.downtimes.downtime_index(span[0]).between(span[1], span[2])
    if overlap:
        return issue(
            "locked_downtime_conflict",
            f"{held.text}（设备 {seed['machine_id']}），但这台设备在 {format_held_time(overlap[0][0])} 至 {format_held_time(overlap[0][1])} 有停机。"
            + held.downtime_message
            + held.action("到工作日历核对这条停机"),
        )
    if seed["start_time"] == seed["end_time"]:
        return _point_problem(context, held, op, batch)
    verdict = _duration_verdict(context, seed, op, batch)
    if verdict == "calendar_unproven":
        return held.calendar_unproven()
    if verdict == "calendar_duration_conflict":
        return issue(
            "locked_calendar_conflict",
            f"{held.text}（设备 {seed['machine_id']}、人员 {seed['operator_id']}），但按现在的工作日历、个人日历和效率重算，"
            "这道工序的开工、完工时间和这段安排对不上（例如其间改成了休息或请假，或工时、效率改过）。"
            + held.keep_message
            + held.action("到工作日历或这个人的个人日历核对这几天"),
        )
    return None


def _duration_verdict(context: _ValidationContext, seed, op, batch) -> Optional[str]:
    """这段安排已核过不压停机（``_timing_problem``），重算只按班次、效率与工时返回三态裁定。"""
    algo = algo_operation(stored_batch_operation(op), None)
    batch_model = stored_batch(batch)
    _, target = target_quantity(op["piece_id"], batch["quantity"])
    effort = internal_operation_effort(
        algo,
        batch_model,
        remaining_quantity=None,
        slot_quantity=cast(int, target),
    )
    return calendar_duration_verdict(
        context.calendar,
        arrangement_row(seed),
        algo,
        batch_model,
        (),
        total_hours_base=float(cast(float, effort.required_standard_hours)),
    )


def _point_problem(context: _ValidationContext, held: HeldSeedLabel, op, batch):
    """零工时安排与采用同口径：按现在的工时、班次和效率，这个时刻本身要成立。"""
    seed = held.seed
    try:
        start, _end = estimate_point_event(
            context.calendar,
            setup_hours=op["setup_hours"],
            unit_hours=op["unit_hours"],
            quantity=target_quantity(op["piece_id"], batch["quantity"])[1],
            machine_id=seed["machine_id"],
            operator_id=seed["operator_id"],
            priority=batch["priority"],
            start=seed["start_time"],
        )
    except PointEventError as exc:
        reason = "这道工序现在有工时，不再是零工时工序。" if exc.code == "point_duration_nonzero" else str(exc)
    except BusinessError:
        return held.calendar_unproven()
    else:
        if start == seed["start_time"]:
            return None
        reason = f"按现在的工作日历，这一刻不能开工，最早要到 {format_held_time(start)}。"
    return issue(
        "locked_point_conflict",
        f"{held.text}，原安排是开工即完工的零工时安排，但{reason}"
        + held.keep_message
        + held.action("到批次管理核对这道工序的工时，或到工作日历核对这一天"),
    )


def _external_problem(context: _ValidationContext, held: HeldSeedLabel, op):
    seed = held.seed
    if external_holds_resources(arrangement_row(seed)):
        return issue(
            "locked_external_resource_conflict",
            f"{held.text}，原安排占着设备 {_name(seed['machine_id'])}、人员 {_name(seed['operator_id'])}，"
            "但这道工序现在是外协，外协安排不能占本厂设备人员。" + held.keep_message + held.action("到批次管理核对这道工序的自制外协设置"),
        )
    days = context.checks.external_days(op)
    expected = seed["start_time"] + timedelta(days=days)
    if expected == seed["end_time"]:
        return None
    return issue(
        "locked_external_cycle_conflict",
        f"{held.text}，但这道外协工序现在的周期是 {number_text(days)} 天，按工作日历应在 {format_held_time(expected)} 回厂，"
        "和原安排的回厂时间对不上（例如改过外协周期或合并分组）。" + held.keep_message + held.action("到批次管理核对这道工序的外协周期"),
    )


_FinishEntry = Tuple[datetime, int, str, str, Any]


def _finish_is_later(cand: _FinishEntry, existing: _FinishEntry) -> bool:
    return (cand[0], cand[1]) > (existing[0], existing[1])


def _finish_group(entry: _FinishEntry) -> Any:
    return entry[4]


def _build_predecessor_finish_bounds(
    facts,
    batches_by_id: Mapping[str, Mapping[str, Any]],
    operations,
    seeded_batch_ids,
    ledger_changes_by_op,
    cycles,
) -> Dict[int, _FinishEntry]:
    """沿批次真实工艺直接前序边（普通链或分件汇合/分流图）线性传播可达异组前道最晚完工/续占预计完工。"""
    ops_by_batch: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for op in operations:
        if op["batch_id"] in seeded_batch_ids:
            ops_by_batch[op["batch_id"]].append(op)
    groups = (
        execution_row_groups(facts, operations)
        if any(op["source"] == "external" for op in operations)
        else {}
    )
    bounds: Dict[int, _FinishEntry] = {}
    for batch_id, batch_ops in ops_by_batch.items():
        own_finishes: Dict[int, _FinishEntry] = {}
        for op in batch_ops:
            op_id = op["id"]
            projection = facts.execution_projections[facts.operation_refs[op_id]]
            if projection.execution_state == "complete":
                own_finishes[op_id] = (
                    parse_operation_event_time(projection.confirmed_finish),
                    op["seq"],
                    op["op_type_name"],
                    "completed",
                    groups.get(op_id),
                )
                continue
            changes = ledger_changes_by_op.get(op_id)
            if changes is not None and changes["disposition_kind"] == "continuation":
                own_finishes[op_id] = (
                    changes["continuation_eta"],
                    op["seq"],
                    op["op_type_name"],
                    "continuation",
                    groups.get(op_id),
                )
                continue
            if op_id in cycles:
                own_finishes[op_id] = (
                    cycles[op_id][1],
                    op["seq"],
                    op["op_type_name"],
                    "completed",
                    groups.get(op_id),
                )
        if not own_finishes:
            continue
        if any(op["piece_id"] is not None for op in batch_ops):
            try:
                works = batch_piece_work(batch_id, batch_ops, batches_by_id[batch_id]["quantity"])
            except PieceAdoptionBlocked:
                continue
            order = [work.op_id for work in works]
            predecessors = {work.op_id: work.predecessor_op_ids for work in works}
        else:
            ordered_ops = sorted(batch_ops, key=lambda op: (op["seq"], op["id"]))
            order = [op["id"] for op in ordered_ops]
            predecessors = {
                op["id"]: () if idx == 0 else (ordered_ops[idx - 1]["id"],)
                for idx, op in enumerate(ordered_ops)
            }
        reachable = reachable_top_two(
            order, predecessors, own_finishes, is_better=_finish_is_later, group_fn=_finish_group,
        )
        for op_id in order:
            worst = select_other_group(reachable[op_id], groups.get(op_id), group_fn=_finish_group)
            if worst is not None:
                bounds[op_id] = worst
    return bounds


def _seed_problem(context: _ValidationContext, held: HeldSeedLabel, op, predecessor_finish: Optional[_FinishEntry]):
    """与候选采用逐行复核同一顺序：先核起日前未报工与前道完工/续占，再核资料资格、物料齐套，再按自制外协核占用与时长。"""
    seed = held.seed
    if held.basis in ("batch_pinned", "baseline_fill") and seed["start_time"] < context.start:
        return issue(
            "locked_before_run_start",
            f"{held.text}，但这道工序尚未报工且原开工早于本次排产起日（{format_held_time(context.start)}）。"
            + held.keep_message
            + held.action("到现场记录补齐报工，或把排产开始日期调早"),
        )
    if predecessor_finish is not None and seed["start_time"] < predecessor_finish[0]:
        finish, pred_seq, pred_name, kind, _pred_group = predecessor_finish
        tail = f"。{SOFT_KEEP_MESSAGE}" if held.is_soft else "，排产会被拦下。"
        if kind == "continuation":
            return issue(
                "locked_predecessor_finish_conflict",
                f"{held.text}，但同批前道第 {pred_seq} 道（{pred_name}）正在加工，"
                f"预计 {format_held_time(finish)} 才完工，晚于这个安排的开工{tail}"
                + held.action("到现场记录核对前道的预计完工时间"),
            )
        return issue(
            "locked_predecessor_finish_conflict",
            f"{held.text}，但同批前道第 {pred_seq} 道（{pred_name}）实际 {format_held_time(finish)} 才完工，"
            f"晚于这个安排的开工{tail}" + held.action("到现场记录核对前道的实际完工时间"),
        )
    batch = context.batches[op["batch_id"]]
    raw = dict(op, machine_id=seed["machine_id"], operator_id=seed["operator_id"])
    problem = arrangement_problem(context.checks, batch, raw, seed["start_time"], context.settings)
    if problem is not None:
        return (
            _resource_problem(held, problem.gaps)
            if problem.code == "resource_invalid"
            else _release_problem(held, batch, problem)
        )
    if seed["source"] == "internal":
        return _timing_problem(context, held, op, batch)
    return _external_problem(context, held, op)


def _cycle_problem(held: HeldSeedLabel, cycle):
    """合并外协组已有实际周期 ``cycle``（开始, 结束）时，同组未报工成员的保留安排必须与它一致，否则排产会拒绝整次计算。"""
    seed = held.seed
    if (seed["start_time"], seed["end_time"]) == cycle:
        return None
    start, end = cycle
    head = f"合并外协组已按报工确认实际周期 {format_held_time(start)} 至 {format_held_time(end)}，但同组"
    body = f"，和实际周期对不上。{SOFT_KEEP_MESSAGE}" if held.is_soft else "，排产会原样保留它，和实际周期对不上，排产会被拦下。"
    return issue(
        "external_cycle_locked_conflict",
        head
        + held.text
        + body
        + f"请到现场记录核对同组报工的实际时间；报工无误时，请{held.release_hint}。",
    )


class RetainedSeedIssue(NamedTuple):
    """单条保留种子复核问题：直接携带工序主键与原始原因字典，由调用方一次投影为公开问题。"""

    op_id: int
    issue: Dict[str, Any]


def validate_retained_seeds(
    facts,
    checks,
    settings,
    batches,
    operations,
    seeds,
    *,
    start,
    hold_window_bounds,
    cycles,
    ledger_changes_by_op,
) -> List[RetainedSeedIssue]:
    """统一逐行复核一组非空保留种子（钉死、不重排时段、A/B 底盘保留共用），返回带 ``op_id`` 的问题清单。"""
    by_id = {op["id"]: op for op in operations}
    has_internal_seeds = any(seed["source"] == "internal" for seed in seeds)
    if has_internal_seeds:
        held_operators = {
            seed["operator_id"]
            for seed in seeds
            if seed["source"] == "internal" and seed["operator_id"] is not None
        }
        calendar = facts.calendar(held_operators)
        downtimes: Optional[RuntimeResourceInputs] = runtime_resource_inputs(facts)
    else:
        calendar = None
        downtimes = None
    context = _ValidationContext(
        checks,
        calendar,
        downtimes,
        settings,
        batches,
        start=start,
    )
    seeded_batch_ids = {by_id[seed["op_id"]]["batch_id"] for seed in seeds}
    predecessor_bounds = _build_predecessor_finish_bounds(
        facts, context.batches, operations, seeded_batch_ids, ledger_changes_by_op, cycles,
    )
    problems: List[RetainedSeedIssue] = []
    for seed in seeds:
        held = HeldSeedLabel(seed, hold_window_bounds)
        op = by_id[seed["op_id"]]
        op_id = op["id"]
        problem = (
            _cycle_problem(held, cycles[op_id])
            if op_id in cycles
            else _seed_problem(context, held, op, predecessor_bounds.get(op_id))
        )
        if problem is not None:
            problems.append(RetainedSeedIssue(op_id, problem))
    return problems
