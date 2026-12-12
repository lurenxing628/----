"""Compare a trial adoption's real published business projection against the live official chassis."""

from __future__ import annotations

from typing import Any, Mapping, Optional, Tuple

from core.models.enums import OperationRequirementRole, OperationSetupState, RetentionReason, ScheduleBasisKind
from core.models.workbench_trial_adoption import TrialAdoptionBlocked
from core.services.workbench.facts.retention import retention_reason
from core.shared.local_datetime import row_interval

_NOTHING_TO_ADOPT_MESSAGE = (
    "试调方案里的正式安排、待料范围与现场执行依据都和当前正式计划一样，没有可以采用的调整，正式计划没有改变。"
)


def _disposition_basis(basis_kind: str, row_retention: str) -> str:
    """将排程行的区间来源与保留原因归约为真实业务处置语义。

    普通未报工行因钉死或来源不重排时段产生的 ``batch_pinned`` / ``hold_window`` / ``baseline_fill`` 标签
    只说明保护来源，本身不改变正式安排与现场执行依据；真正改变业务处置的是完工种子、合并外协实绩与在制续占。
    """
    if basis_kind == ScheduleBasisKind.EXECUTION_SEED.value:
        return ScheduleBasisKind.EXECUTION_SEED.value
    if basis_kind == ScheduleBasisKind.GROUP_ACTUAL_DERIVED.value:
        return ScheduleBasisKind.GROUP_ACTUAL_DERIVED.value
    if row_retention == RetentionReason.WIP_CONTINUATION.value:
        return RetentionReason.WIP_CONTINUATION.value
    return ScheduleBasisKind.PLANNED.value


def _effort_projection(item: Optional[Mapping[str, Any]]) -> Optional[Tuple[Any, ...]]:
    """提取一道工序真正落账的执行性工时语义；旧版无工时账时保留 ``None``，不用 0 填充。

    普通未报工行在试调投影里会被标为 ``retained``（``setup_state`` 仍非 ``retained_in_execution``），
    该临时标签不能凭空制造变化；而在制续占（``retained`` + ``retained_in_execution`` + ``required_standard_hours=None``）
    与普通新排或暂停余段严格区分。
    """
    if item is None:
        return None
    role = item["requirement_role"]
    setup_state = item["setup_state"]
    if role == OperationRequirementRole.RETAINED.value and setup_state != OperationSetupState.RETAINED_IN_EXECUTION.value:
        role = OperationRequirementRole.NEW_SCHEDULE.value
    return (
        role,
        setup_state,
        item["slot_quantity"],
        item["target_quantity"],
        item["remaining_quantity"],
        item["setup_standard_hours"],
        item["processing_standard_hours"],
        item["required_standard_hours"],
        item["external_cycle_days"],
    )


def _proposed_frozen_segments(exec_fact: Any, source: str, entity_refs: Mapping[Tuple[str, str], str]) -> Tuple[Any, ...]:
    if exec_fact is None or source != "internal" or not exec_fact.execution_frozen_segments:
        return ()
    return tuple(
        (
            seg_start,
            seg_end,
            entity_refs["machine", machine_id],
            entity_refs["operator", operator_id],
            report_ref,
        )
        for seg_start, seg_end, machine_id, operator_id, report_ref in exec_fact.execution_frozen_segments
    )


def _current_frozen_segments(current_frozen: Mapping[str, Tuple[Any, ...]], op_ref: str) -> Tuple[Any, ...]:
    segments = current_frozen.get(op_ref)
    if not segments:
        return ()
    return tuple(
        (seg.start, seg.end, seg.machine_ref, seg.operator_ref, seg.report_ref)
        for seg in segments
    )


def _proposed_pause_ref(exec_fact: Any) -> Optional[str]:
    if exec_fact is not None and exec_fact.disposition_kind == "paused":
        return exec_fact.open_pause_ref
    return None


def check_trial_adoptable_work(prepared, outcome, deferred_reasons, live, *, adopted_effort) -> None:
    """无自由待排工序时，按永久工序编号比对拟发布的完整业务投影与当前正式在用底盘；零变化时拦截为
    ``scenario_nothing_to_adopt``。仅在进入工时账比对时按拟发布范围读取 ``adopted_effort``，不提前拷贝整份列表。"""
    if prepared.seeds.to_schedule or live["baseline"]["version"] is None:
        return
    version = live["baseline"]["version"]
    chassis = live["chassis"]
    capture = live["capture"]
    op_refs_by_id = prepared.facts.operation_refs
    op_ids_by_ref = capture.operation_ids_by_ref

    current_by_ref = {row["operation_ref"]: row for row in chassis.plan_rows.values()}
    proposed_by_ref = {op_refs_by_id[row.op_id]: row for row in outcome.validated_payload.schedule_rows}
    if proposed_by_ref.keys() != current_by_ref.keys():
        return

    archive = capture.version_archive_scope(version)
    current_deferred = {
        ref: row["reason"]
        for ref, row in archive.deferred.items()
        if ref in op_ids_by_ref and row["batch_id"] in chassis.batch_ids
    }
    proposed_deferred = {op_refs_by_id[op_id]: reason for op_id, reason in deferred_reasons.items()}
    if proposed_deferred != current_deferred:
        return

    for op_ref, proposed_row in proposed_by_ref.items():
        current_row = current_by_ref[op_ref]
        basis_kind = prepared.basis_kind_by_op_id[proposed_row.op_id]
        row_retention = retention_reason(
            basis_kind,
            retention_source=prepared.seeds.retention_source_by_op_id[proposed_row.op_id],
        )
        current_simple = (
            *row_interval(current_row),
            current_row["machine_id"],
            current_row["operator_id"],
            current_row["source"],
            _disposition_basis(current_row["basis_kind"], current_row["retention_reason"]),
        )
        proposed_simple = (
            proposed_row.start_time,
            proposed_row.end_time,
            proposed_row.machine_id,
            proposed_row.operator_id,
            proposed_row.source,
            _disposition_basis(basis_kind, row_retention),
        )
        if proposed_simple != current_simple:
            return

    history_row = capture.index("ScheduleHistory", "version")[version]
    history_docs = capture.history_documents(history_row)
    execution_facts = prepared.execution_guard.execution_facts
    entity_refs = prepared.facts.refs
    current_frozen = history_docs.parsed_frozen_segments
    for op_ref, proposed_row in proposed_by_ref.items():
        if _proposed_frozen_segments(
            execution_facts.get(proposed_row.op_id), proposed_row.source, entity_refs
        ) != _current_frozen_segments(current_frozen, op_ref):
            return

    current_pauses = history_docs.frozen_pause_refs
    for op_ref, proposed_row in proposed_by_ref.items():
        if _proposed_pause_ref(execution_facts.get(proposed_row.op_id)) != current_pauses.get(op_ref):
            return

    current_efforts = history_docs.operation_effort
    target_refs = proposed_by_ref.keys() | proposed_deferred.keys()
    proposed_efforts = (
        None
        if adopted_effort is None
        else {
            item["operation_ref"]: item
            for item in adopted_effort["items"]
            if item["operation_ref"] in target_refs
        }
    )
    for op_ref in target_refs:
        current_item = None if current_efforts is None else current_efforts.get(op_ref)
        proposed_item = None if proposed_efforts is None else proposed_efforts.get(op_ref)
        if _effort_projection(proposed_item) != _effort_projection(current_item):
            return

    raise TrialAdoptionBlocked("scenario_nothing_to_adopt", _NOTHING_TO_ADOPT_MESSAGE)
