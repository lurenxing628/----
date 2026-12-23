"""Single source of truth for scheduling work fields, work-scope equality and disposition semantics.

Shared by candidate adoption, trial adoption and preflight run admission so non-work edits
(remarks, display names, revision numbers, dated wording) never trigger false staleness.
"""

from __future__ import annotations

from operator import attrgetter, itemgetter
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from core.models.content import content_text, same
from core.models.workbench_execution import ExecutionProjection
from core.services.workbench.facts.version_archive import withdrawn_batch_refs

#: 决定排产与试调交付共用的核心批次工作字段（不含齐套项、交期与钉死）。
_CORE_BATCH_WORK_FIELDS = (
    "batch_id",
    "part_no",
    "quantity",
    "priority",
)
#: 决定排产与工作契约的批次、工序字段；展示名、备注与时间戳不计入工作变更。
BATCH_WORK_FIELDS = (*_CORE_BATCH_WORK_FIELDS, "due_date", "ready_date", "pinned")
OP_WORK_FIELDS = (
    "id",
    "batch_id",
    "piece_id",
    "seq",
    "op_type_id",
    "source",
    "machine_id",
    "operator_id",
    "supplier_id",
    "setup_us",
    "unit_us",
    "ext_us",
)
#: 当前侧完工测算读的字段（启用齐套检查时含齐套日期）：未复核批头齐套与复核模式分阶段物料齐套均由
#: TrialValidator（PreflightChecks.operation_readiness -> _blocked_delivery_batches）唯一裁定，
#: 在制续占与完工实绩保持自身状态；不再比对双义派生缓存列 ready_status。交期由两侧共用的批次头统一判逾期，
#: 钉死不改工时不令试调交付变未知。
DELIVERY_BATCH_WORK_FIELDS = (*_CORE_BATCH_WORK_FIELDS, "ready_date")


def batch_work_fields(*, ready_check: bool) -> Tuple[str, ...]:
    """按来源已受理的 ``ready_check`` 定型工作新鲜度比对的批次字段；关闭齐套检查时 ``ready_date`` 仅作展示。"""
    return BATCH_WORK_FIELDS if ready_check else (*_CORE_BATCH_WORK_FIELDS, "due_date", "pinned")


def delivery_batch_work_fields(*, ready_check: bool) -> Tuple[str, ...]:
    """按来源已受理的 ``ready_check`` 定型试调当前侧交付新鲜度比对的批次字段；关闭齐套检查时排除 ``ready_date``，
    启用齐套检查时齐套与物料阻断由 TrialValidator 唯一裁定，不比对双义派生列 ``ready_status``。"""
    return DELIVERY_BATCH_WORK_FIELDS if ready_check else _CORE_BATCH_WORK_FIELDS


#: 工序按业务键点名的四类永久实体与它们在工序行上的业务键列：候选与试调的工作新鲜度、试调采用与当前侧交付都按它们
#: 核对永久身份，同号删建的实体业务键不变、永久编号变了。
OP_ENTITY_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("machine", "machine_id"),
    ("operator", "operator_id"),
    ("supplier", "supplier_id"),
    ("op_type", "op_type_id"),
)

#: 外协冻结上下文的排产语义字段（不含存储自增行号、备注与捕获时间戳）。
EXTERNAL_CONTEXT_WORK_FIELDS = (
    "operation_id",
    "part_no",
    "sequence",
    "template_operation_id",
    "template_status",
    "group_id",
    "start_sequence",
    "end_sequence",
    "merge_mode",
    "total_us",
    "supplier_id",
    "group_ref",
    "template_operation_ref",
    "origin",
)


def same_work_fields(left: Mapping[str, Any], right: Mapping[str, Any], fields: Sequence[str]) -> bool:
    """Whether ``right`` still holds ``left``'s exact values across ``fields``."""
    return same([left[key] for key in fields], [right[key] for key in fields])


def same_operation_entity_refs(
    op: Mapping[str, Any],
    expected_refs: Mapping[Tuple[str, str], str],
    live_refs: Mapping[Tuple[str, str], str],
) -> bool:
    """Whether every entity ``op`` names by business key (``OP_ENTITY_FIELDS``) is, in ``live_refs``, still the permanent
    entity ``expected_refs`` holds under that key: one deleted and rebuilt under the same code since breaks it."""
    return all(
        op[column] is None or expected_refs.get((kind, op[column])) == live_refs.get((kind, op[column]))
        for kind, column in OP_ENTITY_FIELDS
    )


def _work_values(row: Mapping[str, Any], fields: Sequence[str]) -> List[Any]:
    return [row[key] for key in fields]


def work_scope_text(
    source,
    *,
    baseline_version: Optional[int],
    batch_refs: Iterable[str],
    assigned_resources: Iterable[Tuple[str, str]],
    ready_check: bool,
) -> Optional[str]:
    """``source`` 里这份排产工作范围的规范文本：所选批次（``batch_refs``）在最新正式版（``baseline_version``，调用方
    读快照里已定的版本号，没有正式版时为 None）里的撤出状态、批次工作字段、
    完整工序集合与工序工作字段及永久编号、外协冻结上下文、工序点名实体与参与资源（``assigned_resources``）的永久编号。

    两份来源的文本相等，即排产工作没有变；展示名、备注、修订号与时间戳不进文本。所选批次或它的工序在 ``source`` 里
    缺了永久身份或行、参与资源缺了永久编号时没有文本（``None``）。"""
    selected_batch_refs = sorted(set(batch_refs))
    batch_fields = batch_work_fields(ready_check=ready_check)
    withdrawn = (
        []
        if baseline_version is None
        else sorted(
            withdrawn_batch_refs(source.table("ScheduleBatchWithdrawals"), baseline_version) & set(selected_batch_refs)
        )
    )
    batches_by_id = source.index("Batches", "batch_id")
    batch_ids_by_ref = source.batch_ids_by_ref
    batches, batch_ids = [], set()
    for batch_ref in selected_batch_refs:
        batch_id = batch_ids_by_ref.get(batch_ref)
        if batch_id is None or batch_id not in batches_by_id:
            return None
        batches.append([batch_ref, _work_values(batches_by_id[batch_id], batch_fields)])
        batch_ids.add(batch_id)
    operation_refs = source.operation_refs
    entity_refs = source.entity_refs
    ops = sorted((row for row in source.table("BatchOperations") if row["batch_id"] in batch_ids), key=itemgetter("id"))
    operations = []
    for op in ops:
        operation_ref = operation_refs.get(op["id"])
        if operation_ref is None:
            return None
        operations.append(
            [
                operation_ref,
                _work_values(op, OP_WORK_FIELDS),
                [
                    None if op[column] is None else entity_refs.get((kind, op[column]))
                    for kind, column in OP_ENTITY_FIELDS
                ],
            ]
        )
    op_ids = {op["id"] for op in ops}
    contexts = sorted(
        (
            _work_values(row, EXTERNAL_CONTEXT_WORK_FIELDS)
            for row in source.table("BatchExternalContexts")
            if row["operation_id"] in op_ids
        ),
        key=itemgetter(0),
    )
    resources = []
    for kind, key in sorted(set(assigned_resources)):
        resource_ref = entity_refs.get((kind, key))
        if resource_ref is None:
            return None
        resources.append([kind, key, resource_ref])
    return content_text(
        {
            "baseline_version": baseline_version,
            "withdrawn_batch_refs": withdrawn,
            "batches": batches,
            "operations": operations,
            "external_contexts": contexts,
            "resources": resources,
        }
    )


def same_work_scope(
    archived,
    live,
    *,
    baseline_version: Optional[int],
    batch_refs: Iterable[str],
    assigned_resources: Iterable[Tuple[str, str]],
    ready_check: bool,
) -> bool:
    """Whether ``live`` still holds the exact participating batches, complete operation sets, work fields,
    withdrawal state, external contexts and resource permanent identities of ``archived`` (``work_scope_text``), both
    read against the one official ``baseline_version`` the caller already found equal on both sides."""
    batch_refs, assigned_resources = tuple(batch_refs), tuple(assigned_resources)
    archived_text = work_scope_text(
        archived,
        baseline_version=baseline_version,
        batch_refs=batch_refs,
        assigned_resources=assigned_resources,
        ready_check=ready_check,
    )
    return archived_text is not None and archived_text == work_scope_text(
        live,
        baseline_version=baseline_version,
        batch_refs=batch_refs,
        assigned_resources=assigned_resources,
        ready_check=ready_check,
    )


def _nullable_sort_key(values: Tuple[Any, ...]) -> Tuple[Tuple[bool, Any], ...]:
    return tuple((value is not None, "" if value is None else value) for value in values)


_EXECUTION_SEMANTIC_FIELDS: Tuple[str, ...] = (
    "execution_state",
    "completion_basis",
    "data_quality",
    "target_quantity",
    "target_basis",
    "known_completed_quantity",
    "remaining_quantity",
    "quantity_complete",
    "unknown_record_count",
    "records_complete",
    "first_actual_start",
    "confirmed_finish",
    "finish_estimate",
    "has_effective_pause",
)
_REPORT_SEMANTIC_FIELDS: Tuple[str, ...] = (
    "source",
    "actual_start",
    "actual_end",
    "completed_quantity",
    "effective_processing_hours",
    "actual_machine_ref",
    "actual_operator_ref",
    "temporary_cover",
)
_READ_EXECUTION_OBJ = attrgetter(*_EXECUTION_SEMANTIC_FIELDS)
_READ_EXECUTION_MAP = itemgetter(*_EXECUTION_SEMANTIC_FIELDS)
_READ_REPORT_OBJ = attrgetter(*_REPORT_SEMANTIC_FIELDS)
_READ_REPORT_MAP = itemgetter(*_REPORT_SEMANTIC_FIELDS)
_READ_PAUSE_OBJ = attrgetter("pause_ref", "paused_at")
_READ_PAUSE_MAP = itemgetter("pause_ref", "paused_at")


def execution_semantics(execution: Union[ExecutionProjection, Mapping[str, Any]]) -> Dict[str, Any]:
    """Business execution semantics of one ``ExecutionProjection`` (or its dict snapshot), excluding remarks, actors,
    revisions and display wording while retaining open segments, pause identity/state and finish estimate."""
    if isinstance(execution, ExecutionProjection):
        scalar_values = _READ_EXECUTION_OBJ(execution)
        report_tuples = (_READ_REPORT_OBJ(report) for report in execution.reports)
        data_gaps = execution.data_gaps
        pause_ref, pause_at = (None, None) if execution.open_pause is None else _READ_PAUSE_OBJ(execution.open_pause)
    else:
        scalar_values = _READ_EXECUTION_MAP(execution)
        report_tuples = (_READ_REPORT_MAP(report) for report in execution["reports"])
        data_gaps = execution["data_gaps"]
        open_pause = execution["open_pause"]
        pause_ref, pause_at = (None, None) if open_pause is None else _READ_PAUSE_MAP(open_pause)
    result: Dict[str, Any] = dict(zip(_EXECUTION_SEMANTIC_FIELDS, scalar_values))
    result["data_gap_codes"] = tuple(gap["code"] for gap in data_gaps)
    result["reports"] = tuple(sorted(report_tuples, key=_nullable_sort_key))
    result["open_pause_ref"] = pause_ref
    result["open_pause_at"] = pause_at
    return result


def _external_cycle_semantics(cycle: Optional[Mapping[str, Any]]) -> Optional[Tuple[Any, Any]]:
    if cycle is None:
        return None
    return cycle["start"], cycle["end"]


def disposition_semantics(
    rows: Union[Mapping[str, Mapping[str, Any]], Iterable[Mapping[str, Any]]],
) -> Dict[str, Dict[str, Any]]:
    """Business projection of disposition rows keyed by ``operation_ref``.

    Excludes remarks, operators/actors, revision refs/counts, timestamps and dated wording; retains operation
    identity, status, predecessor graph, scheduled material release day, issue codes and execution progress.
    For skipped/blocked/protected operations, ``material_ready_date`` is projected to ``None`` (window status is
    expressed by ``status`` and ``issue_codes``).
    """
    items = rows.values() if isinstance(rows, Mapping) else rows
    return {
        row["operation_ref"]: {
            "operation_ref": row["operation_ref"],
            "op_id": row["op_id"],
            "batch_ref": row["batch_ref"],
            "batch_id": row["batch_id"],
            "piece_id": row["piece_id"],
            "sequence": row["sequence"],
            "status": row["status"],
            "issue_codes": tuple(item["code"] for item in row["issues"]),
            "material_ready_date": (
                row["material_ready_date"] if row["status"] in ("eligible", "auto_assign_required") else None
            ),
            "predecessor_refs": tuple(row["predecessor_refs"]),
            "external_execution_cycle": _external_cycle_semantics(row.get("external_execution_cycle")),
            "execution": execution_semantics(row["execution"]),
        }
        for row in items
    }
