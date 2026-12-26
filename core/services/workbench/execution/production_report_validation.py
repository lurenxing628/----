"""Lifecycle and execution constraints, rechecked under the outer command lock; the actual machine and operator
are checked in ``production_report_resources``."""

from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from core.models.enums import RetentionReason
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import CLOSED_OUT_MESSAGES, reject
from core.services.execution.ledger_reader import project_loaded_operation
from core.services.execution.projection import (
    actual_period,
    actual_period_basis,
    occupied_segments,
    overlapping_segments,
    report_resource_segments,
    retained_resource_refs,
)
from core.services.workbench.facts.history_documents import FrozenSegment, frozen_segment_from_row
from core.shared.local_datetime import us_to_datetime, us_to_iso
from data.repositories.schedule_version_archive_repo import ScheduleVersionArchiveRepository

from .production_report_dependencies import ReportDependencies

Period = Tuple[Optional[datetime], Optional[datetime]]
FrozenSegmentsLoader = Callable[[str], Sequence[FrozenSegment]]
ProjectionsLoader = Callable[[Sequence[str]], List[ExecutionProjection]]
# 核对算到一半才知道要不要读的事实怎么读：在调用方仍开着的读快照里直接读（``read_now``）；读快照已关闭的核对
# 在读出事实时的库版本上补读（``command_prefetch.read_at_stamp``），库变了就抛 ``FactsChanged``。
DeferredRead = Callable[[Callable[[], Any]], Any]
_ADOPTED_CYCLE_REASONS = (RetentionReason.GROUP_DERIVED.value, RetentionReason.REPORT_PROTECTED.value)

REPORT_VOIDED_MESSAGE = "这条报工已经撤销，不能再补齐、更正或用原单号导入。需要登记实际生产时请新增报工。"


@dataclass(frozen=True)
class AdmittedReportTarget:
    """单条表单与批量文件共用的已准入报工目标（动作、是否结案维护、是否文件导入、目标报工单永久引用）。"""

    action: str
    closed_out: bool
    from_file: bool
    report_ref: Optional[str]


def _reject_if_report_voided(voided: object) -> None:
    if voided:
        reject(REPORT_VOIDED_MESSAGE, "report_voided", 409)


def excel_supplement_target(existing: Mapping[str, Any], operation_ref: str) -> Optional[str]:
    """Excel 按已有同工序单号导入视为补齐该报工单；若该报工单已撤销则当场拒绝，命中活跃单返回其 report_ref。"""
    if existing["operation_ref"] == operation_ref:
        _reject_if_report_voided(existing["voided"])
        return existing["report_ref"]
    return None


def _require_operation_active(facts: Mapping[str, Any], operation_ref: str) -> None:
    if not facts["operations"][operation_ref]["identity_active"]:
        reject("工序已删除，请刷新重选。", "entity_not_found", 404)


_CLOSED_OUT_FILE_CREATE_MESSAGE = (
    "这批已完工结案，不能通过文件新增报工。请删掉这一行；原单补空备注请保留原报工单号，"
    "自制工序修改有效工时或备注请到「现场记录」打开原单点「更正」。"
)


def _require_not_closed_out_forbidden(
    operation_ref: str, action: str, *, closed_out: AbstractSet[str], from_file: bool
) -> bool:
    if operation_ref in closed_out:
        if action in CLOSED_OUT_MESSAGES:
            message = (
                _CLOSED_OUT_FILE_CREATE_MESSAGE if from_file and action == "create" else CLOSED_OUT_MESSAGES[action]
            )
            reject(message, "plan_not_writable", 409)
        return True
    return False


def require_target_admissible(facts, operation_ref, action, *, closed_out) -> None:
    """① 工序存在性（404）与 ② 已结案永久禁令（409 plan_not_writable）。"""
    _require_operation_active(facts, operation_ref)
    _require_not_closed_out_forbidden(operation_ref, action, closed_out=closed_out, from_file=False)


def admit_report_target(
    item: Mapping[str, Any],
    operation_ref: str,
    facts: Mapping[str, Any],
    closed_out: AbstractSet[str],
    *,
    supplement_target: Optional[str],
    from_file: bool,
) -> AdmittedReportTarget:
    """统一解析真实动作（create | supplement | correct）并前置执行 404、结案禁令与已撤销禁令。"""
    _require_operation_active(facts, operation_ref)
    if supplement_target is not None:
        effective_action = "supplement"
        report_ref: Optional[str] = supplement_target
    elif item["action"] == "create":
        effective_action = "create"
        report_ref = None
    else:
        effective_action = item["action"]
        report_ref = item["ref"]
        _reject_if_report_voided(report_ref in facts["voids"])
    is_closed_out = _require_not_closed_out_forbidden(
        operation_ref, effective_action, closed_out=closed_out, from_file=from_file
    )
    return AdmittedReportTarget(
        action=effective_action,
        closed_out=is_closed_out,
        from_file=from_file,
        report_ref=report_ref,
    )


def require_current_plan_task(facts, operation_ref, *, task_ref=None):
    """活跃工序的当前正式计划安排检查（随正式计划换版变化，在事实核票之后执行）。

    ``current_tasks`` 只含当前在用的安排（``WorkbenchExecutionRepository.in_use_task_rows``）：所在批次已在当前正式计划
    登记撤出的工序没有安排，同样拒绝；工序身份失效已由 ``admit_report_target`` / ``require_target_admissible`` 先拒绝。"""
    current = facts["current_tasks"].get(operation_ref)
    if not current:
        reject(
            "这道工序在当前正式计划里没有可登记的安排：还没排产，或所在批次已从当前计划撤出。需要做时请重新排产。",
            "plan_not_writable",
            409,
        )
    if task_ref is not None and task_ref != current["task_ref"]:
        reject("请刷新后选择当前正式计划的工序报工。", "plan_not_writable", 409)
    return current


def quantity_exceeded(after: ExecutionProjection) -> Optional[Dict[str, Any]]:
    """终态累计完工数量超过目标数量时的数据缺口，没超就是 None。"""
    return next((item for item in after.data_gaps if item["code"] == "quantity_exceeded"), None)


def validate_projection_change(after: ExecutionProjection, *, row_number: Optional[int] = None) -> None:
    gap = quantity_exceeded(after)
    if gap is not None:
        raise WorkbenchCommandRejected("constraint_conflict", gap["message"], 409, row_number=row_number)


def validate_report_step(after: ExecutionProjection, *, report_ref: str, row_number: int, is_fact_step: bool) -> None:
    """单步与多步共用的首错顺序：先核验截至该步投影是否超量，再在事实步核验同工序闭合时段重叠。"""
    validate_projection_change(after, row_number=row_number)
    if not is_fact_step:
        return
    overlap = overlapping_segments(occupied_segments(after))
    if overlap is None:
        return
    left, right = overlap
    start, end, other = left if right[2].report_ref == report_ref else right
    message = (
        "这条报工的实际起止时间和报工单 "
        + other.report_no
        + "（"
        + start.isoformat(sep=" ")
        + " 至 "
        + end.isoformat(sep=" ")
        + "）重叠了。同一道工序的报工时段不能重叠，中间留空可以；请核对实际起止时间。"
    )
    raise WorkbenchCommandRejected(
        "constraint_conflict", message, 409, row_number=row_number, fields=("actual_start", "actual_end")
    )


def periods_conflict(mine: Period, theirs: Period) -> bool:
    return any(left is not None and right is not None and left != right for left, right in zip(mine, theirs))


def _periods_agree(mine: Period, theirs: Period) -> bool:
    """两边都填了的时间都相同，且至少有一项两边都填了；只报了开工的那道也算和整组一致。"""
    shared = [(left, right) for left, right in zip(mine, theirs) if left is not None and right is not None]
    return bool(shared) and all(left == right for left, right in shared)


def _period_text(period: Period) -> str:
    start, end = (value.isoformat(sep=" ") if value is not None else "未填" for value in period)
    return "实际开工 " + start + "、实际完工 " + end


def merged_cycle_error(
    dependencies: ReportDependencies, peer_ref: str, peer_period: Period
) -> WorkbenchCommandRejected:
    message = (
        "合并外协组的工序是一起送出、一起回厂的，同组各道的实际开工和实际完工要相同。同组第 "
        + str(dependencies.sequences[peer_ref])
        + " 道已登记"
        + _period_text(peer_period)
        + "。请按相同时间填写；如果那道的时间不对，请先更正那条报工。"
    )
    return WorkbenchCommandRejected("constraint_conflict", message, 409)


def _joins_split_group(mine: Period, peers: List[Tuple[str, Period]]) -> bool:
    """其余各道之间本来就对不上（某一项填了两种以上的时间），而这道改成了和其中一道一致。"""
    split = any(len({period[axis] for _, period in peers if period[axis] is not None}) > 1 for axis in (0, 1))
    return split and any(_periods_agree(mine, theirs) for _, theirs in peers)


def _cycle_blocker(peers: List[Tuple[str, Period]], mine: Period, previous: Period) -> Optional[Tuple[str, Period]]:
    """更正时返回挡住这次登记的同组成员 (工序, 实际周期)；可以放行时返回 None。"""
    # 原本和这道一致的成员先不管（整组逐道挪到新时间）；原本对不上的，更正后要对上。
    unresolved = next(
        (peer for peer in peers if periods_conflict(mine, peer[1]) and not _periods_agree(previous, peer[1])), None
    )
    if unresolved is None or not _joins_split_group(mine, peers):
        return unresolved
    # 其余各道之间本来就对不上（如三道时间各不相同的旧数据），一次更正不可能和每道都对上：
    # 改成和其中一道一致、又没和原本一致的成员分开，就放行，再逐道改齐。
    return next((peer for peer in peers if periods_conflict(mine, peer[1]) and _periods_agree(previous, peer[1])), None)


def _cycle_peer_periods(dependencies: ReportDependencies, operation: Dict[str, Any]) -> List[Tuple[str, Period]]:
    refs = dependencies.cycle_peers(operation)
    return [(ref, actual_period(row)) for ref, row in zip(refs, dependencies.projections(refs))]


def adopted_merged_cycle(
    facts: Mapping[str, Any],
    dependencies: ReportDependencies,
    operation: Mapping[str, Any],
    *,
    closed_out: AbstractSet[str],
) -> Optional[Period]:
    """若 ``operation`` 属于当前正式计划已采用固定的多道合并外协周期（含 ``group_actual_derived`` 派生行），返回该冻结周期。"""
    op_ref = operation["operation_ref"]
    if op_ref in closed_out or op_ref not in dependencies.merged:
        return None
    if len(dependencies.cycles[dependencies.merged[op_ref]]) <= 1:
        return None
    task = facts["current_tasks"][op_ref]
    if task["retention_reason"] not in _ADOPTED_CYCLE_REASONS:
        return None
    return us_to_datetime(task["start_us"]), us_to_datetime(task["end_us"])


def merged_cycle_parted(
    dependencies: ReportDependencies,
    operation: Dict[str, Any],
    before: ExecutionProjection,
    after: ExecutionProjection,
) -> List[Tuple[str, Period]]:
    """改动后同组里原本对得上、现在对不上的成员 (工序, 实际周期)，按工序顺序；与登记、更正同一口径。

    撤销不按这个拦：同组两道各有一条偏早的报工时，单独撤销哪条都会先对不上，只能先撤一条再逐道改齐。
    """
    if operation["source"] != "external":
        return []
    mine, previous = actual_period(after), actual_period(before)
    if mine == previous:
        return []
    return [
        peer
        for peer in _cycle_peer_periods(dependencies, operation)
        if periods_conflict(mine, peer[1]) and not periods_conflict(previous, peer[1])
    ]


def single_merged_cycle_error(
    dependencies: ReportDependencies,
    facts: Mapping[str, Any],
    operation: Dict[str, Any],
    before: ExecutionProjection,
    after: ExecutionProjection,
    *,
    correcting: bool,
    closed_out: AbstractSet[str],
) -> Optional[WorkbenchCommandRejected]:
    """合并外协组一起送出、一起回厂，排产只按同一个实际周期保留整组。

    补登的时间必须和同组已登记的一致。未受当前正式计划采用冻结的组，更正允许先把原本一致的整组中的一道改到新时间，
    再逐道改齐（排产检查会提示未改齐的组）；已由当前正式计划采用固定的组周期禁止单改拆开；
    原本就对不上的，更正后必须对上；其余各道之间也对不上时，更正后至少和其中一道对上。
    """
    if operation["source"] != "external":
        return None
    mine, previous = actual_period(after), actual_period(before)
    if mine == previous:
        return None
    peers = _cycle_peer_periods(dependencies, operation)
    if not peers:
        return None
    frozen_cycle = adopted_merged_cycle(facts, dependencies, operation, closed_out=closed_out)
    if not correcting or (frozen_cycle is not None and periods_conflict(mine, frozen_cycle)):
        blocker = next((peer for peer in peers if periods_conflict(mine, peer[1])), None)
    else:
        blocker = _cycle_blocker(peers, mine, previous)
    if blocker is None:
        return None
    return merged_cycle_error(dependencies, blocker[0], blocker[1])


def _report_segments_changed(before, after):
    """前后都有报工且至少一边多于一条时，逐条比对起止与设备人员；各只有一条时已由时段依据与保留的设备人员比对。"""
    return (
        bool(before.reports and after.reports)
        and (len(before.reports) > 1 or len(after.reports) > 1)
        and report_resource_segments(before) != report_resource_segments(after)
    )


def _constraint_signature(projection):
    return (
        projection.execution_state,
        projection.first_actual_start,
        projection.confirmed_finish,
        projection.known_completed_quantity,
        projection.unknown_record_count,
        actual_period_basis(projection),
        *retained_resource_refs(projection),
    )


def execution_facts_changed(before, after):
    return _constraint_signature(before) != _constraint_signature(after) or _report_segments_changed(before, after)


def project_adopted_rows(
    before: Mapping[str, Any],
    op_ref: str,
    plan_ref: str,
    rows: Sequence[Mapping[str, Any]] = (),
    *,
    voided_ref: Optional[str] = None,
) -> ExecutionProjection:
    """只从 ``recorded_against_plan_ref != plan_ref`` 的版前有效原单子集投影（可选追加修订或剔除待撤销原单）。"""
    base = before["reports"].get(op_ref, {})
    voids = before["voids"]
    histories = {
        report_ref: history
        for report_ref, history in base.items()
        if report_ref not in voids and report_ref != voided_ref and history[-1]["recorded_against_plan_ref"] != plan_ref
    }
    for row in rows:
        report_ref = row["report_ref"]
        histories[report_ref] = [*histories[report_ref], row]
    return project_loaded_operation(dict(before, reports={op_ref: histories}), op_ref)


def adopted_before_projection(
    before: Mapping[str, Any],
    before_projection: ExecutionProjection,
    op_ref: str,
    plan_ref: str,
) -> ExecutionProjection:
    """工序的版前有效原单底座投影：若当前全部有效原单均为版前原单，直接复用 ``before_projection``。"""
    if all(report.recorded_against_plan_ref != plan_ref for report in before_projection.reports):
        return before_projection
    return project_adopted_rows(before, op_ref, plan_ref)


def read_now(reader: Callable[[], Any]) -> Any:
    """在调用方仍开着的读快照里核对时，算到一半才要的事实就地读。"""
    return reader()


def frozen_segments_loader(conn: Any, plan_version: int, read: DeferredRead) -> FrozenSegmentsLoader:
    """按需按 ``(version, operation_ref)`` 主键点查 ``plan_version`` 冻结段的共享回调：仅当跨版开放原单补齐终点时才经 ``read`` 查询。"""
    cached: Dict[str, Tuple[FrozenSegment, ...]] = {}

    def load(op_ref: str) -> Tuple[FrozenSegment, ...]:
        if op_ref not in cached:
            repo = ScheduleVersionArchiveRepository(conn)
            rows = read(partial(repo.list_frozen_segments_for_operation, plan_version, op_ref))
            cached[op_ref] = tuple(frozen_segment_from_row(row) for row in rows)
        return cached[op_ref]

    return load


def _downstream_conflicts(before, after, downstream):
    conflicts = []
    actual_reopened = before.execution_state == "complete" and after.execution_state != "complete"
    actual_finish = actual_period(after)[1]
    for projection in downstream:
        if actual_reopened and projection.execution_state != "unreported":
            conflicts.append(
                {
                    "code": "downstream_requires_completion",
                    "operation_ref": projection.operation_ref,
                }
            )
        actual_start = actual_period(projection)[0]
        if actual_finish is not None and actual_start is not None and actual_finish > actual_start:
            conflicts.append({"code": "downstream_time_conflict", "operation_ref": projection.operation_ref})
    return conflicts


def _upstream_conflicts(after, upstream):
    start = actual_period(after)[0]
    if start is None:
        return []
    finishes = ((row, actual_period(row)[1]) for row in upstream)
    return [
        {"code": "upstream_time_conflict", "operation_ref": row.operation_ref}
        for row, finish in finishes
        if finish is not None and finish > start
    ]


def _report_resources_by_ref(projection: ExecutionProjection) -> Dict[str, Tuple[Optional[str], Optional[str]]]:
    return {
        report.report_ref: (report.actual_machine_ref, report.actual_operator_ref)
        for report in projection.reports
        if report.actual_machine_ref is not None or report.actual_operator_ref is not None
    }


def _actual_resources_changed(before: ExecutionProjection, after: ExecutionProjection) -> bool:
    return _report_resources_by_ref(before) != _report_resources_by_ref(after)


def _adopted_before_view(
    before: ExecutionProjection,
    revised: ExecutionProjection,
    load_frozen_segments: Optional[FrozenSegmentsLoader] = None,
) -> ExecutionProjection:
    """将补填了终点的跨版开放原单按当前正式版冻结段对齐，仅用于采用依据的时段与资源比对。"""
    revised_by_ref = {report.report_ref: report for report in revised.reports}
    closed_open = [
        (report, revised_by_ref[report.report_ref])
        for report in before.reports
        if report.actual_start is not None
        and report.actual_end is None
        and report.report_ref in revised_by_ref
        and revised_by_ref[report.report_ref].actual_end is not None
    ]
    if not closed_open:
        return before
    assert load_frozen_segments is not None
    frozen_by_ref = {seg.report_ref: seg for seg in load_frozen_segments(before.operation_ref)}
    aligned_ends: Dict[str, str] = {}
    for report, rev in closed_open:
        seg = frozen_by_ref.get(report.report_ref)
        if seg is None:
            continue
        seg_start = seg.start.isoformat()
        seg_end = seg.end.isoformat()
        if (
            report.actual_start == seg_start
            and report.actual_machine_ref == seg.machine_ref
            and report.actual_operator_ref == seg.operator_ref
            and rev.actual_start == seg_start
            and rev.actual_end == seg_end
            and rev.actual_machine_ref == seg.machine_ref
            and rev.actual_operator_ref == seg.operator_ref
        ):
            aligned_ends[report.report_ref] = seg_end
    if not aligned_ends:
        return before
    return replace(
        before,
        reports=[
            replace(report, actual_end=aligned_ends[report.report_ref]) if report.report_ref in aligned_ends else report
            for report in before.reports
        ],
    )


def _wip_continuation_conflicts(
    before: ExecutionProjection,
    revised: ExecutionProjection,
    task: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    """在制续占工序的跨版原单逐单保护：版前原单不可撤销且保各自原单开工与人机不变；
    仅采用时冻结的续占开放尾单（``task["continuation_report_ref"]``）允许自由补齐与多次更正完工时刻、
    数量、有效工时与备注，其余版前原单保终点与数量不变。"""
    op_ref = before.operation_ref
    revised_by_ref = {report.report_ref: report for report in revised.reports}
    tail_ref = task["continuation_report_ref"]
    codes: List[str] = []

    def add(code: str) -> None:
        if code not in codes:
            codes.append(code)

    for old in before.reports:
        rev = revised_by_ref.get(old.report_ref)
        if rev is None:
            add("adopted_execution_basis_changed")
            if old.actual_start is not None:
                add("adopted_actual_period_changed")
            if old.actual_machine_ref is not None or old.actual_operator_ref is not None:
                add("adopted_actual_resource_changed")
            continue
        if (rev.actual_machine_ref, rev.actual_operator_ref) != (old.actual_machine_ref, old.actual_operator_ref):
            add("adopted_actual_resource_changed")
        if rev.actual_start != old.actual_start:
            add("adopted_execution_basis_changed")
            add("adopted_actual_period_changed")
        is_tail = old.report_ref == tail_ref
        if not is_tail:
            if rev.completed_quantity != old.completed_quantity:
                add("adopted_execution_basis_changed")
            if rev.actual_end != old.actual_end:
                add("adopted_actual_period_changed")
    return [{"code": code, "operation_ref": op_ref} for code in codes]


def adopted_conflicts(
    before: ExecutionProjection,
    revised: ExecutionProjection,
    source: str,
    *,
    task: Mapping[str, Any],
    load_frozen_segments: Optional[FrozenSegmentsLoader] = None,
) -> List[Dict[str, Any]]:
    """当前正式计划采用了版前报工时，跨版既有报工修订或撤销后改变的采用依据；
    在制续占按原单逐单保护，其余本厂工序与当前正式版冻结段完全一致的开放单补齐视为未偏离。"""
    if source == "internal" and task["retention_reason"] == RetentionReason.WIP_CONTINUATION.value:
        return _wip_continuation_conflicts(before, revised, task)
    conflicts = []
    if (
        before.known_completed_quantity != revised.known_completed_quantity
        or before.unknown_record_count != revised.unknown_record_count
        or before.first_actual_start != revised.first_actual_start
    ):
        conflicts.append({"code": "adopted_execution_basis_changed", "operation_ref": before.operation_ref})
    execution_seed = task["retention_reason"] == RetentionReason.REPORT_PROTECTED.value
    if execution_seed and revised.execution_state != "complete":
        conflicts.append({"code": "adopted_completion_required", "operation_ref": before.operation_ref})
    if source == "external":
        if actual_period(before) != actual_period(revised):
            conflicts.append({"code": "adopted_actual_period_changed", "operation_ref": before.operation_ref})
        return conflicts
    before_basis = _adopted_before_view(before, revised, load_frozen_segments)
    if actual_period_basis(before_basis) != actual_period_basis(revised):
        conflicts.append({"code": "adopted_actual_period_changed", "operation_ref": before.operation_ref})
    if _actual_resources_changed(before_basis, revised):
        conflicts.append({"code": "adopted_actual_resource_changed", "operation_ref": before.operation_ref})
    return conflicts


def execution_conflicts(
    facts,
    before,
    after,
    *,
    dependencies,
    adopted: Optional[Tuple[ExecutionProjection, ExecutionProjection]],
    load_frozen_segments: Optional[FrozenSegmentsLoader] = None,
    projections_at: Optional[ProjectionsLoader] = None,
):
    """Check actual neighbours; cross-version revisions also retain adopted-plan basis protection."""
    operation = facts["operations"][before.operation_ref]
    refs = dependencies.relatives(operation)
    load_projections = dependencies.projections if projections_at is None else projections_at
    upstream = load_projections(dependencies.relatives(operation, predecessors=True))
    downstream = load_projections(refs)
    conflicts = _upstream_conflicts(after, upstream) + _downstream_conflicts(before, after, downstream)
    if adopted is not None:
        adopted_before, adopted_after = adopted
        task = facts["current_tasks"][before.operation_ref]
        conflicts += adopted_conflicts(
            adopted_before,
            adopted_after,
            operation["source"],
            task=task,
            load_frozen_segments=load_frozen_segments,
        )
    return conflicts


def execution_conflict_details(ledger, ledger_scope, conflicts):
    """Public identities, reasons and exact official arrangements for report rejection/preview."""
    refs = list(dict.fromkeys(item["operation_ref"] for item in conflicts))
    operations = ledger.operation_rows(ledger_scope, refs)
    plans = ledger.current_task_map(ledger_scope, refs)
    messages = {
        "upstream_time_conflict": "前道工序的实际完工时间与变更后保留的开工记录冲突",
        "downstream_requires_completion": "后道工序的实际执行依赖本工序完工",
        "downstream_time_conflict": "后道工序时间与变更后的完工记录冲突",
        "adopted_execution_basis_changed": "当前正式计划使用了这次报工的数量或开工记录",
        "adopted_completion_required": "当前正式计划依赖这次完工记录",
        "adopted_actual_period_changed": "当前正式计划使用了这次报工的实际执行时段，变更会改变已确认的时段依据",
        "adopted_actual_resource_changed": "当前正式计划使用了这次报工的实际资源",
    }
    result = []
    for item in conflicts:
        operation = operations[item["operation_ref"]]
        task = plans.get(item["operation_ref"])
        plan = (
            None
            if task is None
            else {
                "plan_ref": task["plan_ref"],
                "task_ref": task["task_ref"],
                "version": task["version"],
                "start": us_to_iso(task["start_us"]),
                "end": us_to_iso(task["end_us"]),
            }
        )
        result.append(
            {
                "code": item["code"],
                "operation_ref": item["operation_ref"],
                "batch_id": operation["batch_id"],
                "operation_code": operation["op_code"],
                "piece_id": operation["piece_id"],
                "operation_label": str(operation["seq"]) + " " + operation["op_type_name"],
                "message": messages[item["code"]],
                "plan": plan,
            }
        )
    return result
