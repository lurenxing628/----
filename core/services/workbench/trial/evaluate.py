"""试调改行与净调重放的内核估时（``CMD_EVALUATE``）。

宿主先准入每一行（``TrialValidator.admit_adjustment``：保护、资源、暂停下界与工时），内核按真实日历估时。拖动
（``plan_edit``）一帧 ``EVAL_MODE_CASCADE_DRAG``，勾选顺延时同一帧按同批前后关系顺延后道；新底稿重放净调
（``replay_adjustments``）一帧 ``EVAL_MODE_REBASE_REPLAY``，合并外协组整组同进退由宿主在发帧前结算
（``rebase.replay_net_edits``）。改动行的区间与估时交给草稿核对复用（``EditedRow``）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    NoReturn,
    Optional,
    Sequence,
    Tuple,
    Union,
    cast,
)

from core.infrastructure.wire_codec import (
    ADJUST_APPLIED,
    ADJUST_CALENDAR_UNPROVEN,
    ADJUST_POINT_CALENDAR_CONFLICT,
    CASCADE_BLOCK_CALENDAR_UNPROVEN,
    CASCADE_BLOCK_ROW_STARTED,
    CASCADE_BLOCK_UNARRANGED_STARTED,
    DUR_SUBJECT_EXTERNAL,
    DUR_SUBJECT_GLOBAL,
    DUR_SUBJECT_OPERATOR,
    EVAL_MODE_CASCADE_DRAG,
    EVAL_MODE_REBASE_REPLAY,
    EvalAdjustmentRow,
    EvalAdjustResultRow,
    EvalCascadeOpRow,
    EvalCascadeRow,
    EvalIndexRow,
    EvalResponse,
)
from core.models.batch import RUSH_BATCH_PRIORITIES
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_effort import OperationEffort
from core.models.workbench_trial import AdmittedTrialChange, reject, same_arrangement
from core.services.workbench.facts.eval_frame import EvalFrame
from core.services.workbench.facts.zero_duration import PointEventError, require_point_work
from core.services.workbench.run.schedule_row_constraints import TrialRowFacts, successor_operation_label
from core.shared.local_datetime import datetime_to_us, us_to_datetime

from .constraints import admitted_spans, original_interval, settle_trial_rows
from .effort import WorkRejection
from .topology import UnarrangedStartedNode, outside_completed_ends_for, source_predecessors_by_ref

if TYPE_CHECKING:
    from .validation import TrialValidator

#: 正工时落不到真实日历上（排产窗口内找不到可排班次）。
UNPROVEN_WORK = "原工时、班表或日期无效，无法计算完工时间。"
_UNPROVEN_POINT = "班表或原工时无效，无法计算完工时间，本次调整未保存。"
_POINT_OFF_SHIFT = "零工时工序的开始时间不在上班时段内，本次调整未保存，请改到可用班次内。"

Span = Tuple[datetime, datetime]
#: 一行原安排的 ``(区间, 点见证)``（``constraints.original_interval``）。
OriginalInterval = Tuple[Span, Any]


class SlotWork(NamedTuple):
    """一行在某个安排上要做的工（内核估时的输入）：``subject`` 是估时依据（``DUR_SUBJECT_*``）。外协按日历周期
    ``work_us``；自制是加急位 ``urgent`` 下的标准工作量，零就是点事件，按所选永久人员的日历推算（``operator_id`` 是他
    在现场的业务键），这名永久人员已删除时按全局工作日历推算（``operator_id`` 为 None）。"""

    subject: int
    urgent: bool
    operator_id: Optional[str]
    work_us: int

    @property
    def external(self) -> bool:
        return self.subject == DUR_SUBJECT_EXTERNAL

    @property
    def point(self) -> bool:
        return not self.external and self.work_us == 0


def slot_work(
    original: Mapping[str, Any],
    arrangement: Mapping[str, Any],
    operator_id: Optional[str],
    duration: Mapping[str, Any],
) -> Union[SlotWork, WorkRejection]:
    """``duration``（``original_duration``）落在 ``arrangement`` 上要做的工：自制工序要有设备和人员，零标准工时只认零准备、
    零单件的真点事件，不成时交回拒绝值（``WorkRejection``）。``operator_id`` 是 ``arrangement`` 所选永久人员在现场的业务键，
    已删除（含删后同号重建的另一人）是 None；加急位取原批次的优先级。"""
    if duration["basis"] == "calendar_days":
        return SlotWork(DUR_SUBJECT_EXTERNAL, False, None, duration["cycle_us"])
    if arrangement["machine_ref"] is None or arrangement["operator_ref"] is None:
        return WorkRejection("resource_required", "请选择设备和人员。")
    if duration["total_us"] == 0:
        try:
            require_point_work(duration["setup_us"], duration["unit_us"], duration["quantity"])
        except PointEventError as exc:
            return WorkRejection(exc.code, str(exc))
    urgent = original["batch"]["priority"] in RUSH_BATCH_PRIORITIES
    subject = DUR_SUBJECT_GLOBAL if operator_id is None else DUR_SUBJECT_OPERATOR
    return SlotWork(subject, urgent, operator_id, duration["total_us"])


@dataclass(frozen=True)
class EditedRow:
    """One row changed in this edit, precomputed for its check: its admitted ``span``, the calendar's estimate of it
    and its admitted original ``(span, witness)``. Its admission (``TrialValidator.admit_adjustment``) already verified
    ``protection.check`` is ``None`` and any admitted ``pause_release_at`` lower bound, so the check reuses all without
    recomputing; its prepared work stays in the check's ``TrialValidator.prepared_slot_work``."""

    span: Span
    estimated_span: Span
    original_interval: OriginalInterval


@dataclass(frozen=True)
class Adjustment:
    """One row admitted for a move (``TrialValidator.admit_adjustment``): the requested resources ``arrangement`` (refs
    and business keys, no times), its prepared work, admitted original interval and the work the kernel estimates."""

    row: Dict[str, Any]
    arrangement: Dict[str, Any]
    prepared: OperationEffort
    original_interval: OriginalInterval
    work: SlotWork

    def arrangement_at(self, span: Span) -> Dict[str, Any]:
        """The row's arrangement on the requested resources over ``span``; once it differs from the source arrangement
        it records the work basis it was estimated on (``operation_effort``)."""
        current = {**self.arrangement, "start": span[0].isoformat(), "end": span[1].isoformat()}
        if not same_arrangement(current, self.row["original"]["arrangement"]):
            current["operation_effort"] = dict(self.prepared.to_dict(), operation_ref=self.row["operation_ref"])
        return current

    def applied(self, span: Span, estimated_span: Span) -> Tuple[Dict[str, Any], EditedRow]:
        return self.arrangement_at(span), EditedRow(span, estimated_span, self.original_interval)

    def estimated(self, start: datetime, result: EvalAdjustResultRow) -> Tuple[Dict[str, Any], EditedRow]:
        """``applied`` on the kernel's estimate ``result`` (``ADJUST_APPLIED``) of the requested ``start``: the row keeps
        ``start`` and ends at the estimated finish."""
        end = us_to_datetime(result.end_us)
        return self.applied((start, end), (us_to_datetime(result.est_start_us), end))


@dataclass(frozen=True)
class ChangedRow:
    """One row touched by ``plan_edit`` with its arrangement before and after the edit."""

    row: Dict[str, Any]
    before: Dict[str, Any]
    after: Dict[str, Any]


@dataclass(frozen=True)
class EditPlan:
    """Complete result of ``plan_edit``: every active row's admitted current span, every edited row's precomputed
    facts, the changed rows to write (the dragged row's change, then its cascaded downstream changes) and the settled
    facts of unmoved same-batch rows, for reuse by ``evaluate_adjusted``. An edit leaving the dragged row's arrangement
    exactly as it is changes no row, admits no span and cascades nothing: it is not written."""

    current_spans: Dict[str, Span]
    edited: Mapping[str, EditedRow]
    changed_rows: Tuple[ChangedRow, ...]
    pre_settled: Mapping[str, TrialRowFacts]


_EMPTY_EDITED: Mapping[str, EditedRow] = MappingProxyType({})
_EMPTY_PRE_SETTLED: Mapping[str, TrialRowFacts] = MappingProxyType({})


def _span(start_us: int, end_us: int) -> Span:
    return us_to_datetime(start_us), us_to_datetime(end_us)


def _operator_ids(adjustments: Iterable[Adjustment]) -> List[str]:
    """估时要按个人日历推算的永久人员（现场业务键），帧的人员目录。"""
    return [item.work.operator_id for item in adjustments if item.work.operator_id is not None]


def _forward(frame: EvalFrame, work: SlotWork, start_us: int) -> None:
    """自制工从 ``start_us`` 起按日历推算；外协周期不看日历。"""
    if not work.external:
        frame.forward_from(start_us)


def _adjustment_row(frame: EvalFrame, adjustment: Adjustment, start_us: int) -> EvalAdjustmentRow:
    work = adjustment.work
    return EvalAdjustmentRow(
        start_us, work.external, work.urgent, frame.operator_ref(work.operator_id)[1], work.work_us
    )


def _adjustment_rejection(adjustment: Adjustment, outcome: int) -> WorkbenchCommandRejected:
    """内核没能把 ``adjustment`` 落到真实日历上（``ADJUST_CALENDAR_UNPROVEN`` / ``ADJUST_POINT_CALENDAR_CONFLICT``）的拒绝。"""
    if outcome == ADJUST_POINT_CALENDAR_CONFLICT:
        return WorkbenchCommandRejected("point_calendar_conflict", _POINT_OFF_SHIFT, 422)
    return WorkbenchCommandRejected(
        "calendar_unproven", _UNPROVEN_POINT if adjustment.work.point else UNPROVEN_WORK, 422
    )


def _reject_cascade(batch_id: str, piece_id: Optional[str], seq: int, op_type_name: str, reason: str) -> NoReturn:
    """顺延被这道后道工序（``reason`` 是它挡住顺延的原因）阻断：整次调整不写入。"""
    label = successor_operation_label(batch_id, piece_id, seq, op_type_name)
    reject(
        "cascade_blocked",
        f"{label}{reason.rstrip('。')}，不能自动顺延，本次调整没有写入。请先处理它，或不勾选“顺延后道工序”。",
        422,
    )


def _batch_predecessors(
    validator: TrialValidator,
    batch_id: str,
    row_refs: AbstractSet[str],
) -> Tuple[Mapping[str, Sequence[str]], Dict[str, datetime]]:
    """The batch's direct predecessor refs by operation ref and the confirmed finishes of its operations without an
    active row (``row_refs``): straight from the draft's rows of the batch, its retired ones included, when every
    source operation of the batch has a row (``TrialOrigin.arranged_refs``); over the whole source batch
    (``source_predecessors_by_ref``) once one has none."""
    origin = validator.origin
    if all(origin.refs_by_op_id[op["id"]] in origin.arranged_refs for op in origin.operations[batch_id]):
        batch_preds: Mapping[str, Sequence[str]] = {
            row["operation_ref"]: row["original"]["predecessor_operation_refs"]
            for row in validator.rows
            if row["original"]["batch"]["batch_id"] == batch_id
        }
    else:
        batch_preds = source_predecessors_by_ref(origin, validator.source_predecessors, batch_id=batch_id)
    return batch_preds, outside_completed_ends_for(batch_preds, validator.live["execution_reported"], in_draft=row_refs)


def _admit_pushed(validator: TrialValidator, row: Dict[str, Any], facts: TrialRowFacts) -> Union[Adjustment, str]:
    """A same-batch row's admission for a push on its own resources over its settled original side, or the message of
    its rejection, which blocks the cascade only if it is pushed."""
    current = row["current"]
    try:
        return validator.admit_adjustment(
            row,
            machine_ref=current["machine_ref"],
            operator_ref=current["operator_ref"],
            start=None,
            original=(facts.original.span, facts.original.witness),
        )
    except WorkbenchCommandRejected as exc:
        return str(exc)


class _Cascade:
    """被拖行所在批次的一次顺延：同批其余有效行按各自现资源一并准入（不给开工，暂停下界由内核顺延时推），未挪行的既有完工
    与真实拓扑起点经逐行结算一次求出（``evaluate_adjusted`` 复用），交内核按拓扑单元顺延。草稿行本身在这里不动：
    ``plan_edit`` 在整次顺延成功后才提交。"""

    def __init__(self, validator: TrialValidator, primary_row, primary: Adjustment, batch_rows, started) -> None:
        self.validator, self.primary_row = validator, primary_row
        self.rows: List[Dict[str, Any]] = batch_rows
        self.row_refs = frozenset(row["operation_ref"] for row in batch_rows)
        self.primary_idx = next(idx for idx, row in enumerate(batch_rows) if row is primary_row)
        self.started: Dict[str, UnarrangedStartedNode] = {node.operation_ref: node for node in started}
        self.current_spans: Dict[str, Span] = admitted_spans(validator.row_identities.active_rows, edited=_EMPTY_EDITED)
        self.settled_other: Mapping[str, TrialRowFacts] = settle_trial_rows(
            [row for row in batch_rows if row is not primary_row],
            validator.origin,
            reported=validator.live["execution_reported"],
            cycles=validator.resolved.cycles,
            standing=validator.live_work.standing_completions,
            current_spans=self.current_spans,
            edited=_EMPTY_EDITED,
            continuation_tails=validator.resolved.continuation_tails,
            admitted_paused_ops=validator.resolved.paused_remainders.keys(),
        )
        self.admissions: List[Union[Adjustment, str]] = [
            primary if row is primary_row else _admit_pushed(validator, row, self.settled_other[row["operation_ref"]])
            for row in batch_rows
        ]
        batch_id = primary_row["original"]["batch"]["batch_id"]
        self.batch_preds, self.outside_ends = _batch_predecessors(validator, batch_id, self.row_refs)
        self.op_refs: List[str] = list(self.batch_preds)

    @classmethod
    def admit(cls, validator: TrialValidator, primary_row, primary: Adjustment) -> Optional[_Cascade]:
        """The cascade of the dragged row's batch; none when the batch has no other active row and no started
        unarranged member."""
        batch_id = primary_row["original"]["batch"]["batch_id"]
        batch_rows = [
            row for row in validator.row_identities.active_rows if row["original"]["batch"]["batch_id"] == batch_id
        ]
        started = [node for node in validator.unarranged_started if node.batch_id == batch_id]
        if len(batch_rows) == 1 and not started:
            return None
        return cls(validator, primary_row, primary, batch_rows, started)

    @property
    def admitted(self) -> List[Adjustment]:
        """The admitted rows, the dragged one included."""
        return [item for item in self.admissions if isinstance(item, Adjustment)]

    def fields(self, frame: EvalFrame) -> Dict[str, Any]:
        """The cascade's wire tables: units come from the operations in graph order (``CascadeOps``), merged external
        groups numbered by first appearance; an operation's first actual start is its live execution's when it has an
        active row here, a started unarranged member's (``UnarrangedStartedNode``) otherwise. The dragged row is
        unchanged when the requested resources keep its permanent identities: a new work basis alone at its current span
        pushes no successor (the host still writes that basis)."""
        op_index = {ref: idx for idx, ref in enumerate(self.op_refs)}
        group_keys = self.validator.source_group_keys
        reported = self.validator.live["execution_reported"]
        groups: Dict[Any, int] = {}
        ops = []
        for ref in self.op_refs:
            key = group_keys[ref]
            group = None if key is None else groups.setdefault(key, len(groups))
            outside = self.outside_ends.get(ref)
            if ref in self.row_refs:
                started = reported[ref].first_actual_start
            else:
                node = self.started.get(ref)
                started = None if node is None else node.first_actual_start
            ops.append(
                EvalCascadeOpRow(
                    group is not None,
                    0 if group is None else group,
                    len(self.batch_preds[ref]),
                    outside is not None,
                    0 if outside is None else datetime_to_us(outside),
                    started is not None,
                    0 if started is None else datetime_to_us(started),
                )
            )
        requested = cast(Adjustment, self.admissions[self.primary_idx]).arrangement
        current = self.primary_row["current"]
        return {
            "cascade_rows": [
                self._row(frame, op_index[row["operation_ref"]], row, admission)
                for row, admission in zip(self.rows, self.admissions)
            ],
            "cascade_ops": ops,
            "cascade_preds": [EvalIndexRow(op_index[pred]) for ref in self.op_refs for pred in self.batch_preds[ref]],
            "cascade_primary_row": self.primary_idx,
            "cascade_primary_unchanged": (requested["machine_ref"], requested["operator_ref"])
            == (current["machine_ref"], current["operator_ref"]),
        }

    def _row(self, frame: EvalFrame, op_idx: int, row, admission) -> EvalCascadeRow:
        """One cascade row at its current span. Its estimate starts no earlier than the dragged row's finish, so only the
        drag opens the calendar horizon (``EvalFrame.cascade_from``)."""
        span = self.current_spans[row["row_ref"]]
        if row is self.primary_row:
            settled_start, finish = span
        else:
            facts = self.settled_other[row["operation_ref"]]
            settled_start, finish = facts.start, facts.finish
        blocked = isinstance(admission, str)
        if blocked:
            external, urgent, operator_idx, work_us = False, False, 0, 0
        else:
            work = admission.work
            external, urgent, operator_idx, work_us = (
                work.external,
                work.urgent,
                frame.operator_ref(work.operator_id)[1],
                work.work_us,
            )
        paused = self.validator.paused_remainders.get(row["operation_ref"])
        return EvalCascadeRow(
            op_idx,
            datetime_to_us(span[0]),
            datetime_to_us(span[1]),
            datetime_to_us(finish),
            datetime_to_us(settled_start),
            self.validator.check_protection(row) is not None,
            blocked,
            external,
            urgent,
            operator_idx,
            work_us,
            paused is not None,
            0 if paused is None else datetime_to_us(paused.pause_release_at),
        )

    def outcome(
        self,
        response: EvalResponse,
        primary_edited: EditedRow,
        edited: Dict[str, EditedRow],
    ) -> Tuple[Dict[str, Span], Tuple[ChangedRow, ...]]:
        """Every active row's current span after the cascade and the cascaded changes; each pushed row's
        ``EditedRow`` goes into ``edited``."""
        if response.cascade_blocked:
            self._reject(response.cascade_block_kind, response.cascade_block_idx)
        spans = self.current_spans
        spans[self.primary_row["row_ref"]] = primary_edited.span
        cascaded = []
        for applied in response.cascade_applied:
            row = self.rows[applied.row_idx]
            span = _span(applied.start_us, applied.end_us)
            after, edited_row = cast(Adjustment, self.admissions[applied.row_idx]).applied(span, span)
            spans[row["row_ref"]] = span
            edited[row["row_ref"]] = edited_row
            cascaded.append(ChangedRow(row, row["current"], after))
        return spans, tuple(cascaded)

    def _reject(self, kind: int, idx: int) -> NoReturn:
        """A blocked unarranged member by its operation; any other block by its row: a calendar that cannot place the
        row, a started row pushed past its first actual start, else the row's own admission rejection."""
        if kind == CASCADE_BLOCK_UNARRANGED_STARTED:
            node = self.started[self.op_refs[idx]]
            _reject_cascade(node.batch_id, node.piece_id, node.seq, node.op_type_name, "已实际开工")
        row, admission = self.rows[idx], self.admissions[idx]
        if kind == CASCADE_BLOCK_CALENDAR_UNPROVEN:
            message = str(_adjustment_rejection(cast(Adjustment, admission), ADJUST_CALENDAR_UNPROVEN))
        elif kind == CASCADE_BLOCK_ROW_STARTED:
            message = "已实际开工"
        else:
            message = cast(str, admission)
        original = row["original"]
        op = original["operation"]
        _reject_cascade(original["batch"]["batch_id"], op["piece_id"], op["seq"], op["op_type_name"], message)


def plan_edit(
    validator: TrialValidator,
    rows: Sequence[Dict[str, Any]],
    intent: AdmittedTrialChange,
) -> EditPlan:
    """Apply ``intent`` to the dragged row and, when ``intent.cascade_downstream`` is True, push affected same-batch
    successors forward in topological order in the same kernel frame, through the same admission and calendar as the
    dragged row. Rejects atomically without mutating ``rows`` on any block or error."""
    primary_row = next((item for item in rows if item["task_ref"] == intent.task_ref), None)
    if primary_row is None:
        reject("task_not_in_draft", "这条工序不属于当前试调草稿，没有调整。请回到本草稿重新选择。", 404)
    # 先核被拖行的保护、资源与工时，被拒时其余行一行都不解析。
    primary = validator.admit_adjustment(
        primary_row,
        machine_ref=intent.machine_ref,
        operator_ref=intent.operator_ref,
        start=intent.start,
        original=original_interval(primary_row),
    )
    cascade = _Cascade.admit(validator, primary_row, primary) if intent.cascade_downstream else None
    admitted = [primary] if cascade is None else cascade.admitted
    frame = EvalFrame(EVAL_MODE_CASCADE_DRAG, (), _operator_ids(admitted))
    start_us = datetime_to_us(intent.start)
    if cascade is None:
        _forward(frame, primary.work, start_us)
        cascade_fields: Dict[str, Any] = {}
    else:
        # 只有自制行按日历推算：主拖与同批准入的顺延行全是外协时，顺延不打开日历视界，也不读工作日历。
        if any(not item.work.external for item in admitted):
            frame.cascade_from(start_us)
        cascade_fields = cascade.fields(frame)
    response = frame.run(
        validator.calendar,
        adjustments=[_adjustment_row(frame, primary, start_us)],
        **cascade_fields,
    )
    result = response.adjust_results[0]
    if result.outcome != ADJUST_APPLIED:
        raise _adjustment_rejection(primary, result.outcome)
    new_primary, primary_edited = primary.estimated(intent.start, result)
    # 新安排与现安排完全相同（含工时依据 operation_effort）就没有改动：不顺延，调用方据此不写入。
    if primary_row["current"] == new_primary:
        return EditPlan({}, {}, (), _EMPTY_PRE_SETTLED)
    edited: Dict[str, EditedRow] = {primary_row["row_ref"]: primary_edited}
    if cascade is None:
        # 有效行的当前区间一次准入，被拖行取它刚算出的区间（能调整的行都是有效行）；退出本次有效范围的行由核对冻结在
        # 重放前底稿（``TrialValidator._exited_row_facts``）。
        current_spans = admitted_spans(validator.row_identities.active_rows, edited=edited)
        cascaded: Tuple[ChangedRow, ...] = ()
        pre_settled = _EMPTY_PRE_SETTLED
    else:
        current_spans, cascaded = cascade.outcome(response, primary_edited, edited)
        pre_settled = cascade.settled_other
    primary_change = ChangedRow(primary_row, primary_row["current"], new_primary)
    # 全部顺延成功后再一次性提交内存行状态，任何失败都不会留下半截修改。
    primary_row["current"] = new_primary
    for item in cascaded:
        item.row["current"] = item.after
    return EditPlan(current_spans, edited, (primary_change, *cascaded), pre_settled)


#: 一条调整的重放结果：改后安排与 ``EditedRow``，或日历拒绝。
Replayed = Union[Tuple[Dict[str, Any], EditedRow], WorkbenchCommandRejected]


def replay_adjustments(validator: TrialValidator, adjustments: Sequence[Tuple[Adjustment, datetime]]) -> List[Replayed]:
    """Replay each admitted ``(adjustment, start)`` at its exact requested start in one kernel frame; nothing to replay
    calls no kernel."""
    if not adjustments:
        return []
    frame = EvalFrame(EVAL_MODE_REBASE_REPLAY, (), _operator_ids(adjustment for adjustment, _start in adjustments))
    wire_rows = []
    for adjustment, start in adjustments:
        start_us = datetime_to_us(start)
        _forward(frame, adjustment.work, start_us)
        wire_rows.append(_adjustment_row(frame, adjustment, start_us))
    response = frame.run(validator.calendar, adjustments=wire_rows)
    return [
        adjustment.estimated(start, result)
        if result.outcome == ADJUST_APPLIED
        else _adjustment_rejection(adjustment, result.outcome)
        for (adjustment, start), result in zip(adjustments, response.adjust_results)
    ]
