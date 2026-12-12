"""Shared row-level resource, readiness, timing and predecessor constraint operators."""

from __future__ import annotations

from collections.abc import Mapping as AbcMapping
from dataclasses import dataclass
from datetime import datetime
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from core.algorithm_contracts.schedule_point_evidence import SchedulePointEvidence
from core.algorithm_runtime.internal_slot import estimate_internal_slot
from core.errors import BusinessError, ValidationError
from core.models.scheduler_public_errors import CALENDAR_NO_WORKING_TIME
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_trial import issue
from core.services.workbench.facts.archived_calendar import planned_machine_span
from core.shared.stored_dates import stored_date

if TYPE_CHECKING:
    from core.algorithm_contracts.types import OpForScheduleAlgo
    from core.models.batch import Batch
    from core.services.workbench.facts.archived_calendar import DowntimeIndex
    from core.services.workbench.run.input_runtime import RuntimeResourceInputs
    from core.services.workbench.trial.topology import DraftPredecessorTopology, UnarrangedStartedNode

#: 试调行一侧的角色，每次核对由 ``trial.constraints.build_trial_intervals`` 一次定死，所有读者只读它。
#: 按完工实绩固定：当前侧是建稿按完工实绩固定、本阶段仍完工的行（``trial.occupancy.holds_completed_anchor``），原安排侧
#: 是来源按完工实绩排成执行种子的行；占本阶段（或来源自己归档）的正时长报工分段，不按计划规则重算。
COMPLETED_ACTUAL = "completed_actual"
#: 按合并外协实际周期固定：当前侧是建稿按合并外协组实际周期固定、这次核对周期仍成立的行，原安排侧是来源按组实际周期
#: 推出的行；不占本厂设备人员。
MERGED_EXTERNAL_ACTUAL = "merged_external_actual"
#: 在制续占：当前侧是本次核对的台账守卫准入了有效续占尾段的行（建稿时已在制、或建稿后现场才开工的都算），原安排侧是
#: 来源按在制续占保留的行；历史段按实占计，尾段占实际设备人员、只核身份与停机，不按标准工时重算。
WIP_CONTINUATION = "wip_continuation"
#: 未证在制：当前侧是已开工（``started`` / ``partial``）、本次既未取得有效续占尾段也未获准入暂停余段的自制有效行。
#: 台账守卫已报出它的阻断（``wip_eta_expired`` / ``paused_remaining_quantity_unknown`` / ``execution_anchor_unproven``
#: 等）；它只占已证实的历史段，释放旧预约段，也不按计划规则或已证实安排的身份再核一遍。
WIP_UNPROVEN = "wip_unproven"
#: 普通预约：其余有行工序（含暂停让机后的未来余段及无完工锚报齐行），预约段占安排的设备人员，已发生报工实绩
#: 同时保留在 ``history_segments``，按计划规则核对。
PLANNED = "planned"

Segment = Tuple[datetime, datetime, Optional[str], Optional[str]]


class TrialSide(NamedTuple):
    """One side (original or current) of one trial row, settled once per check: its admitted display ``span``, its
    ``role`` (``COMPLETED_ACTUAL`` / ``MERGED_EXTERNAL_ACTUAL`` / ``WIP_CONTINUATION`` / ``WIP_UNPROVEN`` /
    ``PLANNED``), the ``segments`` it occupies as ``(start, end, machine_ref, operator_ref)`` by permanent resource
    refs (external work and zero-length spans occupy none), its point ``witness`` (None unless that side is a proven
    point event), its closed/truncated historical ``history_segments`` (non-empty whenever a scheduled row also carries
    reported actual segments, including WIP continuation, paused truncated segments, and unanchored completed-report
    segments), and the ``(machine_ref, operator_ref)`` its resource release is checked on (``checked_resources``: a
    WIP continuation's tail, an unproven WIP's actual resources, a reservation's arrangement; ``(None, None)`` for
    history, external work and the original side)."""

    span: Tuple[datetime, datetime]
    role: str
    segments: Tuple[Segment, ...]
    witness: Optional[SchedulePointEvidence]
    history_segments: Tuple[Segment, ...]
    checked_resources: Tuple[Optional[str], Optional[str]]


class TrialRowFacts(NamedTuple):
    """One trial row's settled facts: its ``original`` and ``current`` sides, its current side's precedence
    endpoints (``start``, ``finish``) settled once via ``fixed_topology.topology_bounds``, the ``execution`` snapshot
    they were settled over (the live one for a draft row still effective, the draft admission's frozen one for a row out
    of the trial's effective scope, the saved one in a scenario), and the current side's selected ``arrangement``: the
    row's current arrangement while it is effective, its pre-replay base (its draft's execution anchor, else its source
    arrangement) once it is out of the trial's effective scope, however it was edited before it left; and
    ``confirmed_finish``, that ``execution``'s resolved confirmed finish while it is a valid completion
    (``is_valid_completed_execution``), else None. Every reader of the row's timepoint execution, its actual finish and
    its current arrangement reads these."""

    original: TrialSide
    current: TrialSide
    start: datetime
    finish: datetime
    execution: Mapping[str, Any]
    arrangement: Mapping[str, Any]
    confirmed_finish: Optional[datetime]

    def side(self, current: bool) -> TrialSide:
        return self.current if current else self.original


class TrialIntervals(NamedTuple):
    """Every trial row's settled facts by permanent operation ref (``rows``; the refs stay when a draft is saved as a
    scenario), and ``current_bounds``: the first current start and the last current end over every row's selected
    current span (``TrialRowFacts.current``)."""

    rows: Mapping[str, TrialRowFacts]
    current_bounds: Tuple[datetime, datetime]


@dataclass(frozen=True)
class PredecessorNode:
    """One operation of a precedence check: ``start`` is its own start, ``finish`` the instant it bounds its
    successors by."""

    key: Any
    op_id: int
    predecessor_keys: Sequence[Any]
    start: datetime
    finish: datetime
    cycle_token: Any
    merged_group_key: Optional[Tuple[Any, Any, Any]]


@dataclass(frozen=True)
class PredecessorViolation:
    kind: str
    op_id: int


def resource_gaps(
    checks: Any,
    batch: Any,
    op: Any,
    *,
    protected_cycle: bool,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    if protected_cycle:
        return checks.protected_resources(op), [], []
    return [], checks.fields(batch, op), checks.resources(op)


def _late_material_day(material_day: Optional[str], start: datetime) -> Optional[str]:
    # SQLite DECLTYPES returns date objects in the application; snapshots use ISO text.
    # batch_model has already rejected invalid dates using the same parser.
    return material_day if material_day and start < datetime.fromisoformat(material_day) else None


def readiness_issues(
    checks: Any,
    batch: Any,
    op: Any,
    start: datetime,
    policy: Mapping[str, Any],
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    problems, material_day = checks.operation_readiness(batch, op, policy)
    return problems, _late_material_day(material_day, start)


def _readiness_code(
    problems: Sequence[Mapping[str, Any]],
    material_day: Optional[str],
    batch: Mapping[str, Any],
    start: datetime,
    policy: Mapping[str, Any],
) -> Optional[str]:
    if problems:
        return "material_not_ready"
    if _late_material_day(material_day, start) is not None:
        return "before_material"
    if policy["ready_check"]:
        ready_day = stored_date(batch["ready_date"])
        if ready_day is not None and start < datetime.fromisoformat(ready_day):
            return "before_ready_date"
    return None


def readiness_problem(
    checks: Any,
    batch: Mapping[str, Any],
    op: Mapping[str, Any],
    start: datetime,
    policy: Mapping[str, Any],
) -> Optional[str]:
    problems, material_day = checks.operation_readiness(batch, op, policy)
    return _readiness_code(problems, material_day, batch, start, policy)


@dataclass(frozen=True)
class ArrangementProblem:
    """一条安排不成立的第一处原因，以及查出它的资料。

    code 为 resource_invalid 时 gaps 是工序资料与设备人员资格的问题；其余原因码时 material_day
    是本序物料到齐日（读不出到齐日为 None）。
    """

    code: str
    gaps: Tuple[Dict[str, Any], ...]
    material_day: Optional[str]


def arrangement_problem(
    checks: Any,
    batch: Mapping[str, Any],
    raw: Mapping[str, Any],
    start_time: datetime,
    settings: Mapping[str, Any],
) -> Optional[ArrangementProblem]:
    """一条非实际安排按现在的资料还成不成立：工序资料和设备人员资格、物料到齐日、齐套日期。

    batch、raw 是原始行，raw 的设备人员换成安排行自己的。都成立返回 None。排产检查核对不重排时段保留的
    原安排用这一口径；候选采用逐行复核在资料资格与物料齐套之间还要核执行和范围，自己组合 resource_gaps 与
    readiness_problem。
    """
    _protected_gaps, field_gaps, res_gaps = resource_gaps(checks, batch, raw, protected_cycle=False)
    if field_gaps or res_gaps:
        return ArrangementProblem("resource_invalid", tuple(field_gaps + res_gaps), None)
    problems, material_day = checks.operation_readiness(batch, raw, settings)
    code = _readiness_code(problems, material_day, batch, start_time, settings)
    return None if code is None else ArrangementProblem(code, (), material_day)


def calendar_duration_verdict(
    calendar: Any,
    row: Any,
    op: OpForScheduleAlgo,
    batch: Batch,
    machine_downtimes: Sequence[Any],
    *,
    total_hours_base: float,
) -> Optional[str]:
    """按真实班次、效率、停机和工时从安排的开工时刻重算一遍，返回三态裁定：
    - 视界内无可用工作班段：``"calendar_unproven"``；
    - 开完工或受限窗对不上：``"calendar_duration_conflict"``；
    - 完全一致：``None``。
    """
    estimate = estimate_internal_slot(
        calendar=calendar,
        op=op,
        batch=batch,
        machine_id=row.machine_id,
        operator_id=row.operator_id,
        base_time=row.start_time,
        prev_end=row.start_time,
        machine_timeline=(),
        operator_timeline=(),
        end_dt_exclusive=None,
        machine_downtimes=machine_downtimes,
        last_op_type_by_machine=None,
        abort_after=None,
        total_hours_base=total_hours_base,
    )
    if estimate.window_block_code == CALENDAR_NO_WORKING_TIME:
        return "calendar_unproven"
    if (
        estimate.window_block_code is not None
        or estimate.start_time != row.start_time
        or estimate.end_time != row.end_time
    ):
        return "calendar_duration_conflict"
    return None


def external_holds_resources(row_or_dict: Any) -> bool:
    """外协安排不能占本厂设备人员。"""
    if isinstance(row_or_dict, AbcMapping):
        return row_or_dict["machine_ref"] is not None or row_or_dict["operator_ref"] is not None
    return row_or_dict.machine_id is not None or row_or_dict.operator_id is not None


def machine_downtime_issues(
    downtime_index: DowntimeIndex, start: datetime, end: datetime, *, task_ref: str
) -> List[Dict[str, Any]]:
    if downtime_index.overlaps(start, end):
        return [issue("machine_downtime", "目标安排与实际设备停机重叠。", task_ref)]
    return []


def merged_external_group_key(original: Mapping[str, Any]) -> Optional[Tuple[Any, Any, Any]]:
    """The ``(batch_id, group_ref, piece_id)`` key of a merged external group, or None."""
    group = original["external_group"]
    if group and group["merge_mode"] == "merged":
        return (original["batch"]["batch_id"], group["group_ref"], original["operation"]["piece_id"])
    return None


def iter_predecessor_violations(nodes: Sequence[PredecessorNode]) -> Iterator[PredecessorViolation]:
    by_key = {node.key: node for node in nodes}
    for node in nodes:
        node_group = node.merged_group_key
        for pred_key in node.predecessor_keys:
            previous = by_key.get(pred_key)
            if previous is None:
                yield PredecessorViolation("predecessor_missing", node.op_id)
                continue
            if node_group is not None and node_group == previous.merged_group_key:
                if previous.cycle_token != node.cycle_token:
                    yield PredecessorViolation("merged_group_split", node.op_id)
                continue
            if previous.finish > node.start:
                yield PredecessorViolation("precedence_violation", node.op_id)


def _draft_row_resource_issues(
    context: Mapping[str, Any], row: Mapping[str, Any], side: TrialSide
) -> List[Dict[str, Any]]:
    """A planned row's field and qualification gaps on its arrangement; any other row's surviving protected identities
    only. A WIP continuation keeps only its operation type's: the ledger guard admitted its effective tail only on live
    permanent resources (``execution_ledger_guard._resource_id``)."""
    original, current, ref = row["original"], row["current"], row["task_ref"]
    op = {**original["operation"], "machine_id": current["machine_id"], "operator_id": current["operator_id"]}
    protected = side.role != PLANNED
    protected_gaps, field_gaps, res_gaps = resource_gaps(context["checks"], original["batch"], op, protected_cycle=protected)
    if protected:
        return [{**item, "task_ref": ref, "severity": "blocker"} for item in protected_gaps
                if side.role != WIP_CONTINUATION or item["code"] == "op_type_missing"]
    found = [{**item, "task_ref": ref, "severity": "blocker"} for item in field_gaps + res_gaps]
    if op["source"] == "external" and external_holds_resources(current):
        found.append(issue("external_internal_resource", "外协工序不能带内部设备人员安排。", ref))
    return found


def _draft_row_time_issues(
    downtimes: RuntimeResourceInputs, row: Mapping[str, Any], context: Mapping[str, Any], facts: TrialRowFacts
) -> List[Dict[str, Any]]:
    """A planned row's estimate against its standard hours and its batch's ready day, and the downtime of each machine
    span its current side occupies (``TrialSide.segments``, on the segment's own permanent machine): a reservation its
    span, a WIP continuation its effective tail; a completed actual (history, not a plan) reads none, external work and
    a point event occupy none (``planned_machine_span``). An estimate that cannot be made is that row's own issue and
    skips only the comparison it feeds: the ready day still checks the row's known start, the downtime its known span."""
    ref = row["task_ref"]
    batch = row["original"]["batch"]
    role = facts.current.role
    found: List[Dict[str, Any]] = []
    start, end = facts.current.span
    if role == PLANNED:
        try:
            est_start, est_end = context["estimate_fn"](row, start, facts.original.witness is not None)
        except WorkbenchCommandRejected as exc:
            # 工时估算的业务拒绝记成这一行的问题；查库故障是 AppError，不在这里接，原样传到命令边界。
            found.append(issue(exc.code, str(exc), ref))
        except (BusinessError, ValidationError, OverflowError):
            found.append(issue("calendar_unproven", "原工时、真实班次或日期无效，未用默认数补齐。", ref))
        else:
            if start != est_start or end != est_end:
                found.append(issue("calendar_duration_conflict", "开完工与原工时、真实日历或效率不一致。", ref))
        if context["settings"]["ready_check"] and batch["ready_date"]:
            ready = context["batch_ready_dates"][batch["batch_id"]]
            if ready.start_at is None:
                found.append(issue("calendar_unproven", "原工时、真实班次或日期无效，未用默认数补齐。", ref))
            elif start < ready.start_at:
                found.append(issue("before_ready_date", "安排早于原批次可开工日期。", ref))
        if row["row_ref"] not in context["edited_row_refs"]:
            paused = context["paused_remainders"].get(row["operation_ref"])
            if paused is not None and start < paused.pause_release_at:
                found.append(issue("before_execution_release", "安排早于暂停后的最早可重排时间。", ref))
    if role == COMPLETED_ACTUAL:
        return found
    ids, source = context["live"]["preflight_facts"].entity_keys_by_ref, row["original"]["operation"]["source"]
    for seg_start, seg_end, machine_ref, _operator_ref in facts.current.segments:
        span = planned_machine_span(source, ids.get(("machine", machine_ref)), seg_start, seg_end, completed=False)
        if span is not None:
            found.extend(machine_downtime_issues(downtimes.downtime_index(span[0]), span[1], span[2], task_ref=ref))
    return found


def evaluate_draft_row(
    downtimes: RuntimeResourceInputs, row: Mapping[str, Any], context: Mapping[str, Any]
) -> Sequence[Dict[str, Any]]:
    """One live row's issues by the role its current side holds (``TrialSide.role``). A completed actual, merged
    external actual cycle or WIP continuation checks protected resource identities only (never today's skills or
    authorizations, nor standard hours, ready day or material readiness); a completed actual skips planned downtime
    too. An unproven WIP checks none: the ledger guard already blocks it (``wip_eta_expired`` /
    ``execution_anchor_unproven``). Whether an anchor still matches its reports is the protection's own issue
    (``row_protections``). A planned row (a paused remainder included) is checked as a plan."""
    protection_issues = context["row_protections"][row["row_ref"]]
    facts = context["trial_intervals"].rows[row["operation_ref"]]
    role = facts.current.role
    if role == WIP_UNPROVEN:
        return protection_issues
    found = _draft_row_resource_issues(context, row, facts.current)
    found.extend(_draft_row_time_issues(downtimes, row, context, facts))
    if role == PLANNED:
        policy = {**context["settings"], "end_date": context["readiness_end_for"](row["operation_ref"])}
        live_batch = context["live"]["capture"].index("Batches", "batch_id")[row["original"]["batch"]["batch_id"]]
        problems, late_material_day = readiness_issues(
            context["checks"], live_batch, row["original"]["operation"], facts.current.span[0], policy,
        )
        found.extend(issue(item["code"], item["message"], row["task_ref"]) for item in problems)
        if late_material_day is not None:
            message = "安排早于本序物料到齐日期，请后移至 " + late_material_day + " 或之后。"
            found.append(issue("before_material_date", message, row["task_ref"]))
    return [*protection_issues, *found]


def batch_operation_label(batch_id: str, piece_id: Optional[str], seq: int, op_type_name: str) -> str:
    """Neutral display label of one operation of batch ``batch_id``, naming its piece when ``piece_id`` is set."""
    piece = f"（分件 {piece_id}）" if piece_id is not None else " "
    return f"{batch_id}{piece}第{seq}道（{op_type_name}）"


def successor_operation_label(batch_id: str, piece_id: Optional[str], seq: int, op_type_name: str) -> str:
    """``batch_operation_label`` of a successor operation."""
    return "后道工序 " + batch_operation_label(batch_id, piece_id, seq, op_type_name)


def _missing_predecessor_issue(
    pred_ref: str,
    topology: DraftPredecessorTopology,
    target: Union[str, UnarrangedStartedNode],
) -> Optional[Dict[str, Any]]:
    """Shared direct-predecessor evidence check for one slotted row (``task_ref``) or ``UnarrangedStartedNode``."""
    if pred_ref in topology.task_refs or pred_ref in topology.outside_completed_ends:
        return None
    inactive = pred_ref in topology.inactive_predecessors
    code = "predecessor_inactive" if inactive else "predecessor_missing"
    related_ref = topology.inactive_predecessors[pred_ref] if inactive else None
    if isinstance(target, str):
        message = (
            "前一道工序已撤出、删除或被工艺同步替换，现场也没有它已确认完工的记录，无法核定这道工序的开工依据。请按最新现场刷新或基于新排产结果重新试调。"
            if inactive
            else "前一道工序不在这份草稿里，现场也没有它已确认完工的记录，系统定不了这道工序的开工时间。"
            "请基于已安排前道的正式计划或候选重新建立试调，或待最新现场补齐后按最新现场刷新。"
        )
        return issue(code, message, target, related_ref)
    label = successor_operation_label(target.batch_id, target.piece_id, target.seq, target.op_type_name)
    message = (
        f"{label}已实际开工，但前一道工序已撤出、删除或被工艺同步替换且现场没有确认完工记录，无法核定开工依据。"
        "请按最新现场刷新或基于新排产结果重新试调。"
        if inactive
        else f"{label}已实际开工，但前一道工序不在这份草稿里且现场没有确认完工记录，无法核定开工依据。"
        "请基于已安排前道的正式计划或候选重新建立试调，或待最新现场补齐后按最新现场刷新。"
    )
    return {
        **issue(code, message, related_task_ref=related_ref, operation_ref=target.operation_ref),
        "batch_id": target.batch_id,
    }


def _external_group_split_issues(
    rows: Sequence[Mapping[str, Any]],
    group_keys: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    """Compare adjacent active slotted members (in source order) within each merged external group."""
    grouped_rows: Dict[Any, List[Mapping[str, Any]]] = {}
    for row in rows:
        target_group = group_keys[row["operation_ref"]]
        if target_group is not None:
            grouped_rows.setdefault(target_group, []).append(row)
    found: List[Dict[str, Any]] = []
    for members in grouped_rows.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda r: (r["original"]["operation"]["seq"], r["original"]["operation"]["id"]))
        for prev_row, curr_row in zip(members, members[1:]):
            prev_cur, curr_cur = prev_row["current"], curr_row["current"]
            if (prev_cur["start"], prev_cur["end"]) != (curr_cur["start"], curr_cur["end"]):
                found.append(issue(
                    "external_group_split", "合并外协组的工序必须保持同一周期。",
                    curr_row["task_ref"], prev_row["task_ref"],
                ))
    return found


def collect_draft_predecessor_issues(
    rows: Sequence[Mapping[str, Any]],
    trial_rows: Mapping[str, TrialRowFacts],
    *,
    unarranged_started: Sequence[UnarrangedStartedNode],
    topology: DraftPredecessorTopology,
) -> List[Dict[str, Any]]:
    """Precedence over ``rows`` and ``unarranged_started``: direct edges check missing or inactive predecessors,
    merged external groups compare adjacent active slotted members in source order, and every direct, merged-group
    and gap-crossing inversion consumes the unified target-group-aware predecessor bounds resolved by ``topology``."""
    group_keys = topology.group_keys
    bounds = topology.bounds
    found: List[Dict[str, Any]] = []
    for row in rows:
        op_ref = row["operation_ref"]
        row_start = trial_rows[op_ref].start
        target_group = group_keys[op_ref]
        for pred_ref in row["original"]["predecessor_operation_refs"]:
            missing = _missing_predecessor_issue(pred_ref, topology, row["task_ref"])
            if missing is not None:
                found.append(missing)
            bound = bounds.get((pred_ref, target_group))
            if bound is not None and bound.finish > row_start:
                found.append(issue("precedence_violation", "后序开工早于前序完工。", row["task_ref"], bound.task_ref))
    found.extend(_external_group_split_issues(rows, group_keys))
    for node in unarranged_started:
        label = successor_operation_label(node.batch_id, node.piece_id, node.seq, node.op_type_name)
        msg = f"{label}已实际开工，前序完工不能晚于它的实际开工时间。"
        target_group = group_keys[node.operation_ref]
        for pred_ref in node.predecessor_operation_refs:
            missing = _missing_predecessor_issue(pred_ref, topology, node)
            if missing is not None:
                found.append(missing)
            bound = bounds.get((pred_ref, target_group))
            if bound is not None and bound.finish > node.first_actual_start:
                found.append(
                    {
                        **issue(
                            "precedence_violation",
                            msg,
                            related_task_ref=bound.task_ref,
                            operation_ref=node.operation_ref,
                        ),
                        "batch_id": node.batch_id,
                    }
                )
    return found
