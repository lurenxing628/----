"""Restore AJ's persisted DTOs exactly; no aggregation, coercion or defaults."""

from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Mapping, Optional

from core.models.workbench_execution import (
    SNAPSHOT_KEYS,
    ExecutionProjection,
    OperationOpenPause,
    ProductionReport,
)
from core.models.workbench_run_compute import fail
from core.services.execution.ledger_reader import AdmittedExecutionProjections


@dataclass(frozen=True)
class PreparedExecutionArchive:
    by_ref: Dict[str, Dict[str, Any]]
    plan_identity: Optional[Dict[str, Any]]

    def resource_refs(self) -> FrozenSet[str]:
        """Every machine and operator the archived effective reports record (``projection_resource_refs`` of each
        restored projection), read from the archived rows without restoring them."""
        return frozenset(
            ref
            for row in self.by_ref.values()
            for report in row["reports"]
            for ref in (report["actual_machine_ref"], report["actual_operator_ref"])
            if ref is not None
        )


def _exact_fields(value, cls) -> None:
    if not isinstance(value, dict) or value.keys() != SNAPSHOT_KEYS[cls]:
        fail(
            "execution_snapshot_invalid",
            "存下来的报工记录内容不完整，这次排产没有开始。请刷新重试；仍不行请联系维护人员。",
        )


def prepare_execution_projections(payload) -> PreparedExecutionArchive:
    """Validate complete saved fields once without building public ledger DTOs, returning ``PreparedExecutionArchive``.

    The prepared rows retain all report/audit values for display and quantity
    readers, while workers materialize their DTOs through the adapter below.
    """
    if not isinstance(payload, list):
        fail(
            "execution_snapshot_invalid",
            "存下来的工序执行记录格式不对，这次排产没有开始。请刷新重试；仍不行请联系维护人员。",
        )
    by_ref: Dict[str, Dict[str, Any]] = {}
    for value in payload:
        _exact_fields(value, ExecutionProjection)
        reports = value["reports"]
        if not isinstance(reports, list):
            fail(
                "execution_snapshot_invalid",
                "存下来的逐次报工格式不对，这次排产没有开始。请刷新重试；仍不行请联系维护人员。",
            )
        for report in reports:
            _exact_fields(report, ProductionReport)
        open_pause = value["open_pause"]
        if open_pause is not None:
            _exact_fields(open_pause, OperationOpenPause)
            if not all(type(open_pause[key]) is str for key in SNAPSHOT_KEYS[OperationOpenPause]):
                fail(
                    "execution_snapshot_invalid",
                    "存下来的暂停让机记录格式不对，这次排产没有开始。请刷新重试；仍不行请联系维护人员。",
                )
        finish_estimate = value["finish_estimate"]
        if finish_estimate is not None and type(finish_estimate) is not str:
            fail(
                "execution_snapshot_invalid",
                "存下来的预计完工记录格式不对，这次排产没有开始。请刷新重试；仍不行请联系维护人员。",
            )
        if type(value["has_effective_pause"]) is not bool:
            fail(
                "execution_snapshot_invalid",
                "存下来的暂停标记格式不对，这次排产没有开始。请刷新重试；仍不行请联系维护人员。",
            )
        ref = value["operation_ref"]
        if not isinstance(ref, str) or ref in by_ref:
            fail(
                "execution_snapshot_invalid",
                "存下来的工序编号不对或者有重复，这次排产没有开始。请刷新重试；仍不行请联系维护人员。",
            )
        by_ref[ref] = value
    plan_identity = payload[0]["plan_identity"] if payload else None
    return PreparedExecutionArchive(by_ref=by_ref, plan_identity=plan_identity)


def restore_execution_projection(row: Mapping[str, Any]) -> ExecutionProjection:
    """Materialize one ``ExecutionProjection`` DTO from an already-admitted execution archive row."""
    return ExecutionProjection(
        **{
            **row,
            "reports": [ProductionReport(**report) for report in row["reports"]],
            "open_pause": None if row["open_pause"] is None else OperationOpenPause(**row["open_pause"]),
        }
    )


def restore_execution_projections(prepared: PreparedExecutionArchive) -> AdmittedExecutionProjections:
    """Materialize the worker DTOs indexed by ``operation_ref`` from an already-admitted execution archive."""
    return AdmittedExecutionProjections(
        by_ref={ref: restore_execution_projection(row) for ref, row in prepared.by_ref.items()},
        plan_identity=prepared.plan_identity,
    )
