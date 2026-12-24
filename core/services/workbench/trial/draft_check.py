"""试调草稿核对的内核评估（``EVAL_MODE_VALIDATE_ONLY``）。

逐行的资质、估时、开工下界与停机，前序与合并外协组周期，以及资源占用，一帧交内核裁定；字段缺口、受保护行的工种与
供应商身份、物料齐套留在宿主。宿主按原顺序与原文案把问题装回：逐行问题，前序问题，按内容去重后接占用问题。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from itertools import chain
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from core.infrastructure.wire_codec import (
    DUR_CONFLICT,
    DUR_UNPROVEN,
    EVAL_MODE_VALIDATE_ONLY,
    OCC_HOLD_INTERVAL,
    OCC_HOLD_RELEASE,
    QUAL_PLANNED,
    QUAL_PROTECTED,
    VIOLATION_EXECUTION_INTERVAL_UNKNOWN,
    VIOLATION_EXECUTION_RELEASE_UNKNOWN,
    VIOLATION_EXECUTION_RESOURCE_OVERLAP,
    VIOLATION_EXECUTION_RESOURCE_UNKNOWN,
    VIOLATION_MACHINE_OVERLAP,
    VIOLATION_OPERATOR_OVERLAP,
    EvalBoundQueryRow,
    EvalDowntimeQueryRow,
    EvalDurQueryRow,
    EvalOccCheckRow,
    EvalOccHolderRow,
    EvalOccIntervalRow,
    EvalQualQueryRow,
    EvalResponse,
)
from core.models.content import content_text
from core.models.enums import DeferredOperationReason
from core.models.workbench_trial import issue, reject
from core.services.workbench.facts.archived_calendar import planned_machine_span
from core.services.workbench.facts.eval_frame import EvalFrame, qual_issue, qualification_fields
from core.services.workbench.run import schedule_occupancy_constraints as occupancy_constraints
from core.services.workbench.run.schedule_row_constraints import (
    COMPLETED_ACTUAL,
    PLANNED,
    WIP_CONTINUATION,
    WIP_UNPROVEN,
    TrialIntervals,
)
from core.shared.local_datetime import datetime_to_us

from .draft_precedence import DraftPrecedence
from .effort import WorkRejection
from .evaluate import UNPROVEN_WORK, EditedRow, SlotWork
from .facts import occupancy_context

if TYPE_CHECKING:
    from .topology import DraftPredecessorTopology
    from .validation import TrialValidator

_OCCUPANCY_ISSUES = {
    VIOLATION_MACHINE_OVERLAP: ("machine_overlap", "设备安排重叠。"),
    VIOLATION_OPERATOR_OVERLAP: ("operator_overlap", "人员安排重叠。"),
    VIOLATION_EXECUTION_RESOURCE_OVERLAP: ("execution_resource_overlap", "与现场已报工的设备或人员占用时间重叠。"),
    VIOLATION_EXECUTION_RELEASE_UNKNOWN: (
        "execution_resource_release_unknown",
        "该设备或人员上还有未完工的在加工工序，无法确认何时可用。",
    ),
    VIOLATION_EXECUTION_INTERVAL_UNKNOWN: (
        "execution_resource_interval_unknown",
        "现场报工的起止时间不完整，无法确认设备或人员是否空闲。",
    ),
    VIOLATION_EXECUTION_RESOURCE_UNKNOWN: (
        "execution_resource_unknown",
        "部分现场报工未填设备或人员，无法判断是否存在时间冲突。",
    ),
}

#: 一条等内核裁定的行内问题：``(查询表, 查询下标, 命中时报的问题；资质与估时是任务引用，按判定码出问题)``。
_Pending = Tuple[str, int, Any]


@dataclass(frozen=True)
class TrialUnarrangedMaterial:
    """Live material readiness check for one participating unarranged source-deferred operation."""

    reason: str
    ready_date: Optional[str]


def check_unarranged_deferred_materials(
    validator: TrialValidator,
    *,
    effective_refs: FrozenSet[str],
    settings: Mapping[str, Any],
    readiness_for: Callable[[str, int], Tuple[List[Dict[str, Any]], Optional[str]]],
) -> Dict[str, TrialUnarrangedMaterial]:
    """Check live material readiness for participating unarranged source-deferred operations without touching issues."""
    if not settings["ready_check"]:
        return {}
    origin = validator.origin
    targets = [
        (op_ref, member)
        for op_ref, member in origin.unarranged.items()
        if op_ref in origin.source_deferred and op_ref in effective_refs and op_ref in origin.participating_refs
    ]
    if not targets:
        return {}
    evaluated_day = validator.live["evaluated_at"].date().isoformat()
    result: Dict[str, TrialUnarrangedMaterial] = {}
    for op_ref, member in targets:
        op = member["operation"]
        problems, material_day = readiness_for(op["batch_id"], op["id"])
        codes = {item["code"] for item in problems}
        if DeferredOperationReason.MATERIAL_AFTER_WINDOW.value in codes:
            reason = DeferredOperationReason.MATERIAL_AFTER_WINDOW.value
        elif DeferredOperationReason.MATERIAL_NOT_READY.value in codes:
            reason = DeferredOperationReason.MATERIAL_NOT_READY.value
        elif problems:
            reason = "material_readiness_unconfirmed"
        elif material_day is not None and material_day > evaluated_day:
            reason = "material_scheduled_in_window"
        else:
            reason = "source_deferred_now_ready"
        result[op_ref] = TrialUnarrangedMaterial(reason=reason, ready_date=material_day)
    return result


class _DraftCheck:
    """一次草稿核对的内核查询，按问题出来的先后记下；``issues`` 用内核的判定把它们装回问题。"""

    def __init__(
        self, validator: TrialValidator, intervals: TrialIntervals, *, settings, readiness_for, edited, row_protections
    ) -> None:
        self.validator, self.checks, self.intervals = validator, validator.checks, intervals
        self.settings, self.readiness_for = settings, readiness_for
        self.edited: Mapping[str, EditedRow] = edited
        self.row_protections: Mapping[str, List[Dict[str, Any]]] = row_protections
        self.machines: Set[str] = set()
        self.operators: Set[str] = set()
        self.work_types: Set[str] = set()
        self.qual: List[Tuple[int, Optional[str], Optional[str], Optional[str]]] = []
        # 估时、停机与下界查询的时刻在登记时换成微秒，编帧时直接用。
        self.dur: List[Tuple[SlotWork, int, int]] = []
        self.downtime: List[Tuple[str, int, int]] = []
        self.bound: List[Tuple[int, int]] = []
        self.parts: List[Union[Dict[str, Any], _Pending]] = []
        self.material_ready_days: Dict[str, str] = {}

    def row(self, row: Mapping[str, Any]) -> None:
        """One live row by the role its current side holds (``TrialSide.role``): its protection issues, then its
        resources; a planned row (a paused remainder included) its estimate, ready day and pause bound; every role but a
        completed actual the downtime of each machine span it occupies; a planned row last its material readiness. An
        unproven WIP checks nothing more: the ledger guard already blocks it."""
        facts = self.intervals.rows[row["operation_ref"]]
        role = facts.current.role
        self.parts.extend(self.row_protections[row["row_ref"]])
        if role == WIP_UNPROVEN:
            return
        self._resources(row, role)
        if role == PLANNED:
            self._planned_times(row, facts)
        if role != COMPLETED_ACTUAL:
            self._downtimes(row, facts.current.segments)
        if role == PLANNED:
            self._readiness(row, facts.current.span[0])

    def _resources(self, row: Mapping[str, Any], role: str) -> None:
        """A planned row's field gaps, then an internal one's qualifications on its arrangement; any other row's
        surviving protected identities only. A WIP continuation keeps only its operation type's: the ledger guard
        admitted its effective tail only on live permanent resources (``execution_ledger_guard._resource_id``)."""
        original, current, ref = row["original"], row["current"], row["task_ref"]
        op = original["operation"]
        external = op["source"] == "external"
        if role == PLANNED:
            self.parts.extend(_blocker(item, ref) for item in self.checks.fields(original["batch"], op))
            if not external:
                self._qualification(QUAL_PLANNED, op["op_type_id"], current, ref)
            return
        self.parts.extend(
            _blocker(item, ref)
            for item in self.checks.protected_work_identity(op)
            if role != WIP_CONTINUATION or item["code"] == "op_type_missing"
        )
        if role != WIP_CONTINUATION and not external:
            self._qualification(QUAL_PROTECTED, None, current, ref)

    def _qualification(self, kind: int, work_type: Optional[str], arrangement: Mapping[str, Any], ref: str) -> None:
        """The kernel's qualification query on the permanent resources ``arrangement`` chose, by their live keys
        (``TrialValidator.live_key``), never by the codes it recorded: one deleted since, even with another created
        under its code, is no resource of the query (missing, or a lost protected identity)."""
        machine = self.validator.live_key("machine", arrangement["machine_ref"])
        operator = self.validator.live_key("operator", arrangement["operator_ref"])
        for key, keys in ((work_type, self.work_types), (machine, self.machines), (operator, self.operators)):
            if key is not None:
                keys.add(key)
        self.parts.append(("qual", len(self.qual), ref))
        self.qual.append((kind, work_type, machine, operator))

    def _planned_times(self, row: Mapping[str, Any], facts: Any) -> None:
        """A planned row's estimate against its standard hours, its batch's ready day and its paused remainder's
        lower bound. An estimate that cannot be made is that row's own issue and skips only the comparison it feeds."""
        ref = row["task_ref"]
        start, end = facts.current.span
        start_us, end_us = datetime_to_us(start), datetime_to_us(end)
        edited = self.edited.get(row["row_ref"])
        if edited is not None:
            if (start, end) != edited.estimated_span:
                self.parts.append(issue("calendar_duration_conflict", "开完工时间与工序工时或班表不一致。", ref))
        else:
            work = self.validator.draft_row_work(row, point_proven=facts.original.witness is not None)
            if isinstance(work, WorkRejection):
                self.parts.append(issue(work.code, work.message, ref))
            else:
                if work.operator_id is not None:
                    self.operators.add(work.operator_id)
                self.parts.append(("dur", len(self.dur), ref))
                self.dur.append((work, start_us, end_us))
        batch = row["original"]["batch"]
        if self.settings["ready_check"] and batch["ready_date"]:
            ready = self.validator.batch_ready_dates[batch["batch_id"]]
            if ready.start_at is None:
                self.parts.append(issue("calendar_unproven", UNPROVEN_WORK, ref))
            else:
                self._bound(start_us, ready.start_at, issue("before_ready_date", "安排早于原批次可开工日期。", ref))
        if edited is None:
            paused = self.validator.paused_remainders.get(row["operation_ref"])
            if paused is not None:
                self._bound(
                    start_us,
                    paused.pause_release_at,
                    issue("before_execution_release", "安排早于暂停后的最早可重排时间。", ref),
                )

    def _bound(self, start_us: int, bound: datetime, found: Dict[str, Any]) -> None:
        self.parts.append(("bound", len(self.bound), found))
        self.bound.append((start_us, datetime_to_us(bound)))

    def _downtimes(self, row: Mapping[str, Any], segments) -> None:
        """The downtime of each machine span the current side occupies (``TrialSide.segments``, on the segment's own
        permanent machine): a reservation its span, a WIP continuation its effective tail; external work and a point
        event occupy none (``planned_machine_span``)."""
        source = row["original"]["operation"]["source"]
        for seg_start, seg_end, machine_ref, _operator_ref in segments:
            span = planned_machine_span(
                source, self.validator.live_key("machine", machine_ref), seg_start, seg_end, completed=False
            )
            if span is not None:
                machine, start, end = span
                self.machines.add(machine)
                self.parts.append(
                    (
                        "downtime",
                        len(self.downtime),
                        issue("machine_downtime", "排程时间与设备停机时段重叠。", row["task_ref"]),
                    )
                )
                self.downtime.append((machine, datetime_to_us(start), datetime_to_us(end)))

    def _readiness(self, row: Mapping[str, Any], start: datetime) -> None:
        op = row["original"]["operation"]
        problems, material_day = self.readiness_for(row["original"]["batch"]["batch_id"], op["id"])
        if material_day is not None:
            self.material_ready_days[row["operation_ref"]] = material_day
        self.parts.extend(issue(item["code"], item["message"], row["task_ref"]) for item in problems)
        if material_day and start < datetime.fromisoformat(material_day):
            message = "安排早于本序物料到齐日期，请后移至 " + material_day + " 或之后。"
            self.parts.append(issue("before_material_date", message, row["task_ref"]))

    def fields(self, frame: EvalFrame) -> Dict[str, Any]:
        """The row queries on ``frame``'s directories, each encoded once; on the way every internal estimate opens the
        calendar horizon from its start and every downtime query must lie inside it."""
        dur_queries = []
        for work, start_us, end_us in self.dur:
            if not work.external:
                frame.forward_from(start_us)
            dur_queries.append(
                EvalDurQueryRow(
                    work.subject,
                    work.urgent,
                    frame.operator_ref(work.operator_id)[1],
                    start_us,
                    end_us,
                    work.work_us,
                )
            )
        downtime_queries = []
        for machine, start_us, end_us in self.downtime:
            frame.cover(start_us, end_us)
            downtime_queries.append(EvalDowntimeQueryRow(frame.machines[machine], start_us, end_us))
        return {
            "qual_queries": [
                EvalQualQueryRow(
                    kind, *frame.work_type_ref(work_type), *frame.machine_ref(machine), *frame.operator_ref(operator)
                )
                for kind, work_type, machine, operator in self.qual
            ],
            "dur_queries": dur_queries,
            "downtime_queries": downtime_queries,
            "bound_queries": [EvalBoundQueryRow(start_us, bound_us) for start_us, bound_us in self.bound],
        }

    def issues(self, response: EvalResponse) -> List[Dict[str, Any]]:
        violations: Dict[int, List[int]] = {}
        for item in response.qual_violations:
            violations.setdefault(item.query_idx, []).append(item.code)
        hits = {
            "bound": {item.idx for item in response.bound_violations},
            "downtime": {item.idx for item in response.downtime_hits},
        }
        found: List[Dict[str, Any]] = []
        for part in self.parts:
            if isinstance(part, dict):
                found.append(part)
                continue
            table, idx, payload = part
            if table == "qual":
                found.extend(_blocker(qual_issue(code), payload) for code in violations.get(idx, ()))
            elif table == "dur":
                verdict = response.dur_verdicts[idx].verdict
                if verdict == DUR_CONFLICT:
                    found.append(issue("calendar_duration_conflict", "开完工时间与工序工时或班表不一致。", payload))
                elif verdict == DUR_UNPROVEN:
                    found.append(issue("calendar_unproven", UNPROVEN_WORK, payload))
            elif idx in hits[table]:
                found.append(payload)
        return found


def _blocker(item: Mapping[str, Any], ref: str) -> Dict[str, Any]:
    return {**item, "task_ref": ref, "severity": "blocker"}


class _Occupancy:
    """The draft's resource occupancy on the kernel's numbering: task index is the row's position among the checked
    rows, operations numbered by first appearance. Only the holders on a resource some release check uses are encoded:
    the kernel looks holders up by the checks' resources alone (``occupancy.go`` ``unproven``)."""

    def __init__(self, occupancy: occupancy_constraints.DraftOccupancy, rows) -> None:
        self.occupancy = occupancy
        self.tasks = [row["task_ref"] for row in rows]
        checked = {
            resource
            for check in occupancy.checks
            for resource in (("machine", check.machine_id), ("operator", check.operator_id))
        }
        self.holders = [
            (code, kind, key, ref)
            for code, holders in (
                (OCC_HOLD_RELEASE, occupancy.release_holders),
                (OCC_HOLD_INTERVAL, occupancy.interval_holders),
            )
            for (kind, key), refs in holders.items()
            if (kind, key) in checked
            for ref in sorted(refs)
        ]

    def resources(self, machines: Set[str], operators: Set[str]) -> None:
        """The segments' and the checks' resources; every encoded holder sits on a check's resource."""
        for segment in self.occupancy.segments:
            _add(machines, segment.machine_id)
            _add(operators, segment.operator_id)
        for check in self.occupancy.checks:
            _add(machines, check.machine_id)
            _add(operators, check.operator_id)

    def fields(self, frame: EvalFrame) -> Dict[str, Any]:
        task_index = {ref: idx for idx, ref in enumerate(self.tasks)}
        operations: Dict[str, int] = {}
        occupancy = self.occupancy
        return {
            "max_occupancy_issues": occupancy_constraints.MAX_OCCUPANCY_ISSUES,
            "occ_resource_unknown": occupancy.resource_unknown,
            "occ_intervals": [
                EvalOccIntervalRow(
                    segment.start_us,
                    segment.end_us,
                    operations.setdefault(segment.operation_ref, len(operations)),
                    segment.role,
                    0 if segment.task_ref is None else task_index[segment.task_ref],
                    *frame.machine_ref(segment.machine_id),
                    *frame.operator_ref(segment.operator_id),
                )
                for segment in occupancy.segments
            ],
            "occ_holders": [
                EvalOccHolderRow(
                    code,
                    operations.setdefault(ref, len(operations)),
                    *frame.machine_ref(key if kind == "machine" else None),
                    *frame.operator_ref(key if kind == "operator" else None),
                )
                for code, kind, key, ref in self.holders
            ],
            "occ_checks": [
                EvalOccCheckRow(
                    task_index[check.task_ref],
                    operations.setdefault(check.operation_ref, len(operations)),
                    *frame.machine_ref(check.machine_id),
                    *frame.operator_ref(check.operator_id),
                )
                for check in occupancy.checks
            ],
        }

    def issues(self, response: EvalResponse) -> List[Dict[str, Any]]:
        if response.occ_limit_exceeded:
            reject("validation_too_large", "冲突数量超过 50000 条上限，请缩小调整范围后重试。", 413)
        return [
            issue(
                *_OCCUPANCY_ISSUES[item.code],
                self.tasks[item.task_idx] if item.has_task else None,
                self.tasks[item.related_task_idx] if item.has_related else None,
            )
            for item in response.occ_issues
        ]


def _add(keys: Set[str], key: Optional[str]) -> None:
    if key is not None:
        keys.add(key)


def _occupancy_since(live: Mapping[str, Any], rows, intervals: TrialIntervals) -> datetime:
    """试调行可以挪到来源排产起日之前：范围外历史实占从最早的安排行、续占尾段与来源起日中最早者起核对。按建稿完工实绩
    固定的行（当前侧 COMPLETED_ACTUAL）只保留自己的历史实绩，不把范围外保护起点无故拉早；完工已被撤销或降级的锚定行退回
    普通安排，照常从它的起点补读；更早开工的有效尾段从尾段起点补读。"""
    since = live["window_start"]
    for row in rows:
        side = intervals.rows[row["operation_ref"]].current
        if side.role != COMPLETED_ACTUAL:
            since = min(since, side.span[0], *(segment[0] for segment in side.segments))
    return since


def draft_constraint_issues(
    validator: TrialValidator,
    intervals: TrialIntervals,
    *,
    settings: Mapping[str, Any],
    readiness_for: Callable[[str, int], Tuple[List[Dict[str, Any]], Optional[str]]],
    edited: Mapping[str, EditedRow],
    row_protections: Mapping[str, List[Dict[str, Any]]],
    topology: DraftPredecessorTopology,
    base_issues: Sequence[Dict[str, Any]],
    piece_issues: Sequence[Dict[str, Any]],
) -> Tuple[Tuple[Dict[str, Any], ...], occupancy_constraints.DraftOccupancy, Dict[str, str]]:
    """A trial draft's constraint issues over its live rows (``TrialValidator.row_identities.active_rows``), each
    reported once: every row's issues and the precedence issues are deduplicated by content with ``base_issues`` and
    ``piece_issues`` in their order; the occupancy issues come out of the kernel already unique and share no code with
    the rest. More occupancy issues than ``MAX_OCCUPANCY_ISSUES`` reject the whole check rather than truncate it.

    ``edited`` are this edit's precomputed rows; an unedited planned row's work is the check's
    (``TrialValidator.draft_row_work``). Every query is registered before the frame runs, so the work calendar is read
    only when some row estimates on it (``EvalFrame.needs_work_calendar``) and the downtime table only when some row
    plans machine time."""
    live = validator.live
    rows = validator.row_identities.active_rows
    since = _occupancy_since(live, rows, intervals)
    check = _DraftCheck(
        validator,
        intervals,
        settings=settings,
        readiness_for=readiness_for,
        edited=edited,
        row_protections=row_protections,
    )
    for row in rows:
        check.row(row)
    predecessors = DraftPrecedence(rows, intervals, validator.unarranged_started, topology)
    # 范围外占用只认当前正式计划在用底盘的安排；整批结案退出的批次只剩真实报工，由执行占用一处核对。
    occupancy = _Occupancy(
        occupancy_constraints.draft_occupancy(
            rows,
            occupancy_context(live, since),
            active_refs=validator.row_identities.active_refs,
            trial_intervals=intervals,
            chassis_rows=live["chassis"].plan_rows,
            chassis_facts=validator.resolved.chassis_execution_facts,
            continuation_tails=validator.resolved.continuation_tails,
            since=since,
        ),
        rows,
    )
    occupancy.resources(check.machines, check.operators)
    frame = EvalFrame(EVAL_MODE_VALIDATE_ONLY, check.machines, check.operators, check.work_types)
    downtimes = (
        live["preflight_facts"].captured_tables(("MachineDowntimes",))["MachineDowntimes"] if check.downtime else ()
    )
    planned_qual = any(kind == QUAL_PLANNED for kind, *_ in check.qual)
    response = frame.run(
        validator.calendar,
        downtimes=downtimes,
        **qualification_fields(validator.checks, frame, planned_qual=planned_qual),
        **check.fields(frame),
        **predecessors.fields(),
        **occupancy.fields(frame),
    )
    occupancy_issues = occupancy.issues(response)
    unique = {
        content_text(item): item
        for item in chain(base_issues, check.issues(response), predecessors.issues(response), piece_issues)
    }
    return (*unique.values(), *occupancy_issues), occupancy.occupancy, check.material_ready_days
