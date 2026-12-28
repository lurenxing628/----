"""候选采用的一帧 ``CMD_EVALUATE``（ValidateOnly）：载荷准入第一步解析出的行组装一次、调一次内核，之后的
点见证、载荷汇总、占用重叠与逐行约束都读这一帧的判定（``AdoptionVerdicts``）。

只编载荷准入第一步交出的结构合格行（``parse_schedule_rows``），其余行留给第二步照原样报错。每行在编码时一次定下
Python 这一半：实绩与续占身份、受保护行的工种与供应商身份、新安排的工序资料缺口、零时长行的零工时依据；资料已有缺口
的行不再问内核。内核那一半按行记下查询下标：资质（自制新安排的计划资质、自制受保护行的设备人员身份、外协行占本厂资源
三选一）、按日历的时长（要证班次的零时长自制行的点、走到时长复核的正时长自制行、走到周期复核的外协行）、占机区间的停机
命中；候选新安排与历史实占的占用重叠是整帧一个判定。每行起止只换算一次，时长、停机与占用共用。日历表只在本帧按日历
推算时、停机表只在本帧有停机查询时取，缺的在一次补读里取齐；资质三表只在本帧有计划资质查询时编。
"""

from __future__ import annotations

from datetime import datetime
from itertools import chain
from typing import (
    TYPE_CHECKING,
    Any,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
    cast,
)

from core.errors import BusinessError, ErrorCode
from core.infrastructure.wire_codec import (
    DUR_CONFLICT,
    DUR_SUBJECT_EXTERNAL,
    DUR_SUBJECT_OPERATOR,
    DUR_UNPROVEN,
    EVAL_MODE_VALIDATE_ONLY,
    QUAL_EXTERNAL,
    QUAL_PLANNED,
    QUAL_PROTECTED,
    EvalAdoptSegmentRow,
    EvalDowntimeQueryRow,
    EvalDurQueryRow,
    EvalQualQueryRow,
    EvalResponse,
)
from core.models.batch import RUSH_BATCH_PRIORITIES, Batch
from core.models.duration import external_cycle_us
from core.models.enums import ScheduleBasisKind
from core.models.schedule_arrangement import (
    ValidatedSchedulePayload,
    ValidatedScheduleRow,
    admit_schedule_rows,
    parse_schedule_rows,
)
from core.models.scheduler_public_errors import CALENDAR_LOOP_EXHAUSTED_MESSAGE
from core.services.workbench.facts.archived_calendar import planned_machine_span
from core.services.workbench.facts.calendar_inputs import CAPTURE_CALENDAR_TABLES
from core.services.workbench.facts.eval_frame import EvalCalendar, EvalFrame, qualification_fields
from core.services.workbench.facts.zero_duration import PointEventError
from core.shared.local_datetime import datetime_to_us

from .candidate_payload_checks import check_candidate_payload, replays_actual_point, require_point_row
from .input_effort import slot_standard_us
from .input_execution import ExecutionGuardState

if TYPE_CHECKING:
    from .input import PreparedBusinessInput


def unproven_release(guard: Any, row: Any) -> bool:
    """``row`` 的设备或人员在排产起日之后有起止不成区间的历史报工，无法证明何时可用。"""
    return row.machine_id in guard.unproven_machine_ids or row.operator_id in guard.unproven_operator_ids


def point_calendar_conflict() -> PointEventError:
    """零时长行的时刻不在真实班次上：从它推出的是另一时刻。"""
    return PointEventError("point_calendar_conflict", "零工时工序的时间不符合实际班表，不能采用。")


class _Row(NamedTuple):
    """一条载荷行：复核要读的工序资料、Python 这一半的事实与它的内核查询下标（没问为 None）。``point`` 是零时长行点见证
    的去处：Python 零工时依据不成立时是它的拒绝，要按本帧点判定证班次的是查询下标，正时长行与原样重放已完工实绩的点为
    None。"""

    row: ValidatedScheduleRow
    batch: Batch
    disposition: Mapping[str, Any]
    completed: bool
    continuation: bool
    protected: bool
    gaps: bool
    qual: Optional[int]
    duration: Optional[int]
    downtime: Optional[int]
    point: Union[None, int, PointEventError]


class AdoptionVerdicts:
    """一次正式采用复核这一帧的判定：载荷准入第一步解析出的行按位置编码、调一次内核，再由第二步按行序结算点见证并汇总
    载荷错误，通过后核候选整体规则（``check_candidate_payload``）。``payload`` 是已核验载荷，``resource_overlap`` 是候选
    新安排与历史实占的占用重叠，``first_problem`` 按发布复核同一顺序给出首个逐行问题。"""

    def __init__(self, business: PreparedBusinessInput, payload: Sequence[ValidatedScheduleRow]) -> None:
        self._business = business
        checks = business.facts.checks()
        ops = {op.id: op for op in business.operations}
        parsed = parse_schedule_rows(
            payload, operation_sources=business.operation_sources, allowed_op_ids=business.allowed_op_ids
        )
        frame = EvalFrame(
            EVAL_MODE_VALIDATE_ONLY,
            {row.machine_id for row in parsed.rows if row.machine_id is not None},
            {row.operator_id for row in parsed.rows if row.operator_id is not None},
            {
                work_type
                for work_type in (ops[row.op_id].op_type_id for row in parsed.rows if row.source == "internal")
                if work_type is not None
            },
        )
        queries = _Queries(frame)
        dispositions = {item["op_id"]: item for item in business.dispositions}
        # 逐行判定按 ``parsed.rows`` 的位置：准入通过后与已核验载荷的行一一对应。
        self._rows: Tuple[_Row, ...] = tuple(
            _encode_row(queries, business, checks, ops, dispositions, row) for row in parsed.rows
        )
        planned_qual = any(query.kind == QUAL_PLANNED for query in queries.qual)
        response = _run(
            business, checks.catalogs, queries, **qualification_fields(checks, frame, planned_qual=planned_qual)
        )
        self._qual = [False] * len(queries.qual)
        for violation in response.qual_violations:
            self._qual[violation.query_idx] = True
        self._downtime = [False] * len(queries.downtimes)
        for hit in response.downtime_hits:
            self._downtime[hit.idx] = True
        self._durations = [item.verdict for item in response.dur_verdicts]
        self.resource_overlap = response.adopt_overlap
        self.payload: ValidatedSchedulePayload = admit_schedule_rows(
            parsed, lambda k: self._point_proven(self._rows[k].point)
        )
        check_candidate_payload(business, self.payload)

    def _point_proven(self, point: Union[None, int, PointEventError]) -> bool:
        """零时长行的点见证：零工时依据不成立按它的拒绝报出；班次推不出是日历异常，与发布按 Python 日历推算同一种报错；
        推出另一时刻是不在班次上。"""
        if isinstance(point, PointEventError):
            raise point
        if point is not None:
            verdict = self._durations[point]
            if verdict == DUR_UNPROVEN:
                raise BusinessError(ErrorCode.CALENDAR_ERROR, CALENDAR_LOOP_EXHAUSTED_MESSAGE)
            if verdict == DUR_CONFLICT:
                raise point_calendar_conflict()
        return True

    def first_problem(self) -> Optional[str]:
        for item in self._rows:
            problem = self._problem(item)
            if problem is not None:
                return problem
        return None

    def _problem(self, item: _Row) -> Optional[str]:
        """受保护周期只核身份，完工实绩不再核别的，自制在制续占再核资源释放与尾段停机；新安排核资料资格、齐套与暂停
        释放；自制再核资源释放与按日历的时长（视界内算不出归 calendar_unproven，班次或停机对不上归冲突），外协核不占
        本厂资源，新安排再核周期（组实绩派生成员的周期在候选整体规则里已按种子原样核过）。"""
        row = item.row
        guard = self._business.execution_guard
        internal = row.source == "internal"
        if item.protected:
            identity_lost = item.gaps or (internal and self._qual[cast(int, item.qual)])
            if identity_lost:
                return "protected_resource_invalid"
            if item.completed:
                return None
            if item.continuation:
                if unproven_release(guard, row):
                    return "execution_resource_interval_unknown"
                if item.downtime is not None and self._downtime[item.downtime]:
                    return "calendar_duration_conflict"
                return None
        else:
            if internal and self._qual[cast(int, item.qual)]:
                return "resource_invalid"
            problem = _start_before_release(item, self._business.settings, guard)
            if problem is not None:
                return problem
        if internal:
            if unproven_release(guard, row):
                return "execution_resource_interval_unknown"
            if item.duration is None:
                return None
            verdict = self._durations[item.duration]
            if verdict == DUR_UNPROVEN:
                return "calendar_unproven"
            if verdict == DUR_CONFLICT or self._downtime[cast(int, item.downtime)]:
                return "calendar_duration_conflict"
            return None
        if self._qual[cast(int, item.qual)]:
            return "external_resource_conflict"
        if item.protected:
            return None
        return "external_duration_conflict" if self._durations[cast(int, item.duration)] == DUR_CONFLICT else None


class _Queries:
    """本帧逐行追加的内核查询：每条交回它的下标。非完工正时长自制行同时按行序记作计划段（``plan``），整帧的占用段由
    ``adopt_segments`` 交出。"""

    def __init__(self, frame: EvalFrame) -> None:
        self.frame = frame
        self.qual: List[EvalQualQueryRow] = []
        self.durations: List[EvalDurQueryRow] = []
        self.downtimes: List[EvalDowntimeQueryRow] = []
        self._planned: List[EvalAdoptSegmentRow] = []
        self._planned_machines: Set[Optional[str]] = set()
        self._planned_operators: Set[Optional[str]] = set()

    def ask_qual(self, kind: int, work_type: Optional[str], row: ValidatedScheduleRow) -> int:
        frame = self.frame
        self.qual.append(
            EvalQualQueryRow(
                kind,
                *frame.work_type_ref(work_type),
                *frame.machine_ref(row.machine_id),
                *frame.operator_ref(row.operator_id),
            )
        )
        return len(self.qual) - 1

    def ask_work(self, urgent: bool, row: ValidatedScheduleRow, start_us: int, end_us: int, work_us: int) -> int:
        """自制行 ``row``（起止 ``[start_us, end_us]``）从开工按本人日历推 ``work_us`` 有效工时（0 是点）。"""
        self.frame.forward_from(start_us)
        return self._ask(
            EvalDurQueryRow(
                DUR_SUBJECT_OPERATOR,
                urgent,
                self.frame.operators[cast(str, row.operator_id)],
                start_us,
                end_us,
                work_us,
            )
        )

    def ask_cycle(self, start_us: int, end_us: int, cycle_us: int) -> int:
        """外协行（起止 ``[start_us, end_us]``）的自然周期。"""
        return self._ask(EvalDurQueryRow(DUR_SUBJECT_EXTERNAL, False, 0, start_us, end_us, cycle_us))

    def _ask(self, query: EvalDurQueryRow) -> int:
        self.durations.append(query)
        return len(self.durations) - 1

    def ask_downtime(self, machine_id: str, start_us: int, end_us: int) -> int:
        self.frame.cover(start_us, end_us)
        self.downtimes.append(EvalDowntimeQueryRow(self.frame.machines[machine_id], start_us, end_us))
        return len(self.downtimes) - 1

    def plan(self, row: ValidatedScheduleRow, start_us: int, end_us: int) -> None:
        """非完工正时长自制行 ``row`` 的计划段，按两侧资源编一行。"""
        frame = self.frame
        self._planned.append(
            EvalAdoptSegmentRow(
                start_us,
                end_us,
                False,
                *frame.machine_ref(row.machine_id),
                *frame.operator_ref(row.operator_id),
            )
        )
        self._planned_machines.add(row.machine_id)
        self._planned_operators.add(row.operator_id)

    def adopt_segments(self, guard: ExecutionGuardState) -> List[EvalAdoptSegmentRow]:
        """计划段在前，与计划段同资源的历史实占段在后：完工与续占工序的历史段，加上暂停让机工序的历史段与范围外实占
        （``historical_occupancies``），只留至少一侧落在某条计划段设备或人员上的段，另一侧不同资源时编为无资源。历史段
        彼此重叠合法，只占无计划资源的那一侧不会参与任何涉及计划的重叠，裁掉不改判定；没有计划段就没有占用段，不扫历史。"""
        if not self._planned:
            return []
        frame, machines, operators = self.frame, self._planned_machines, self._planned_operators
        facts = guard.execution_facts
        spans = chain(
            (
                segment
                for op_id in chain(guard.execution_completed_op_ids, guard.execution_continuation_op_ids)
                for segment in facts[op_id].execution_resource_segments
            ),
            ((occ.start_time, occ.end_time, occ.machine_id, occ.operator_id) for occ in guard.historical_occupancies),
        )
        history = [
            EvalAdoptSegmentRow(
                datetime_to_us(start),
                datetime_to_us(end),
                True,
                *frame.machine_ref(machine_id if machine_id in machines else None),
                *frame.operator_ref(operator_id if operator_id in operators else None),
            )
            for start, end, machine_id, operator_id in spans
            if machine_id in machines or operator_id in operators
        ]
        return self._planned + history if history else self._planned


def _start_before_release(item: _Row, settings: Mapping[str, Any], guard: ExecutionGuardState) -> Optional[str]:
    """新安排的开工早于本序物料到齐日、批次齐套日（按设置核齐套时）或暂停后的最早可重排时刻。物料到齐日是本次采用重建
    业务准备时这道工序的处置行定下的（``run_input_rows._classification`` / ``classify_rows``），暂停释放是同一次业务准备
    的执行事实（``guard``），齐套日是 ``batch_model`` 解析过的；物料未齐与资料缺口在那里已判为跳过或整次拦下，这里只核
    开工时刻。"""
    row = item.row
    start = row.start_time
    material = item.disposition["material_ready_date"]
    if material is not None and start < datetime.fromisoformat(material):
        return "before_material"
    ready_day = item.batch.ready_date
    if settings["ready_check"] and ready_day is not None and start < datetime.fromisoformat(ready_day):
        return "before_ready_date"
    if row.op_id in guard.execution_paused_op_ids and start < cast(
        datetime, guard.execution_facts[row.op_id].pause_release_at
    ):
        return "before_execution_release"
    return None


def _encode_row(
    queries: _Queries,
    business: PreparedBusinessInput,
    checks: Any,
    ops: Mapping[int, Any],
    dispositions: Mapping[int, Mapping[str, Any]],
    row: ValidatedScheduleRow,
) -> _Row:
    op = ops[row.op_id]
    batch = business.batches[op.batch_id]
    internal = row.source == "internal"
    urgent = batch.priority in RUSH_BATCH_PRIORITIES
    guard = business.execution_guard
    completed = row.op_id in guard.execution_completed_op_ids
    continuation = row.op_id in guard.execution_continuation_op_ids
    group_derived = business.basis_kind_by_op_id[row.op_id] == ScheduleBasisKind.GROUP_ACTUAL_DERIVED.value
    protected = completed or continuation or group_derived
    # 新安排的工序资料缺口（工种、工时、外协供应商与周期）在本次采用重建业务准备时已逐道核过，有缺口即整次拦下
    # （``run_input_rows._classification`` 的 ``checks.fields``）；受保护行的工种与供应商身份那里不核，在这里核。
    gaps = protected and bool(checks.protected_work_identity(vars(op)))
    start_us, end_us = datetime_to_us(row.start_time), datetime_to_us(row.end_time)
    if internal and start_us < end_us and not completed:
        queries.plan(row, start_us, end_us)
    point = _point(queries, business, ops, dispositions, urgent, row, start_us, end_us) if start_us == end_us else None
    qual = duration = downtime = None
    if not gaps:
        if internal:
            qual = queries.ask_qual(QUAL_PROTECTED if protected else QUAL_PLANNED, op.op_type_id, row)
        elif not (completed or continuation):
            qual = queries.ask_qual(QUAL_EXTERNAL, None, row)
        span = planned_machine_span(row.source, row.machine_id, row.start_time, row.end_time, completed=completed)
        if span is not None:
            downtime = queries.ask_downtime(span[0], start_us, end_us)
        if not (completed or continuation):
            if span is not None:
                duration = queries.ask_work(
                    urgent, row, start_us, end_us, slot_standard_us(op, batch, guard.execution_facts)
                )
            elif not internal and not group_derived:
                # 没设周期的外协新安排已由资料缺口（external_days_missing）拦下。
                duration = queries.ask_cycle(
                    start_us, end_us, cast(int, external_cycle_us(op.ext_us, business.external_contexts[op.id]))
                )
    return _Row(
        row,
        batch,
        dispositions[row.op_id],
        completed,
        continuation,
        protected,
        gaps,
        qual,
        duration,
        downtime,
        point,
    )


def _point(
    queries: _Queries,
    business: PreparedBusinessInput,
    ops: Mapping[int, Any],
    dispositions: Mapping[int, Mapping[str, Any]],
    urgent: bool,
    row: ValidatedScheduleRow,
    start_us: int,
    end_us: int,
) -> Union[None, int, PointEventError]:
    """零时长行 ``row``（起止 ``[start_us, end_us]``）点见证的去处（``_Row.point``）：零工时依据先在 Python 核
    （``require_point_row``），原样重放已完工实绩（``replays_actual_point``）的直接成立、不问内核，其余按本人日历
    问一条零工时的点。"""
    try:
        require_point_row(business, row, ops, dispositions)
    except PointEventError as refusal:
        return refusal
    return None if replays_actual_point(business, row) else queries.ask_work(urgent, row, start_us, end_us, 0)


def _run(
    business: PreparedBusinessInput,
    catalogs: Mapping[str, Any],
    queries: _Queries,
    **fields: Any,
) -> EvalResponse:
    """一次取齐本帧要的日历表（本帧按日历推算时）与停机表（有停机查询时），连同本帧的查询与占用段调内核。"""
    frame = queries.frame
    names = (
        *(CAPTURE_CALENDAR_TABLES if frame.needs_work_calendar else ()),
        *(("MachineDowntimes",) if queries.downtimes else ()),
    )
    tables = business.facts.captured_tables(names)
    return frame.run(
        EvalCalendar(tables.__getitem__, catalogs),
        downtimes=tables["MachineDowntimes"] if queries.downtimes else (),
        qual_queries=queries.qual,
        dur_queries=queries.durations,
        downtime_queries=queries.downtimes,
        adopt_segments=queries.adopt_segments(business.execution_guard),
        **fields,
    )
