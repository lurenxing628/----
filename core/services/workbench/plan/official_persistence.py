"""An already validated complete plan, prepared with no transaction open and written in the caller's write lock.

``prepare_official_plan`` builds every row, the frozen history segments, the frozen process relations
(``ScheduleVersionRelations``), the critical chain (``ScheduleCriticalChain``) and the audit from the validated
evidence, draws the plan's and tasks' random refs and encodes every row's insert parameters;
``write_official_plan_in_tx`` inserts the head (letting ``AUTOINCREMENT`` allocate the version) and writes them under it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, TypedDict

from core.infrastructure.operation_logging import OperationLogger
from core.services.workbench.facts.arrangement_segments import HistorySegment, arrangement_segments
from core.services.workbench.facts.candidate_facts import RESOURCE_TABLES
from core.services.workbench.facts.gantt_graph import compute_critical_chain
from core.services.workbench.facts.history_documents import (
    FrozenExecutionSegment,
    frozen_schedule_scalars,
)
from core.services.workbench.facts.production_capture import FactsCaptureBase
from core.services.workbench.facts.retention import retention_reason
from core.services.workbench.facts.scheduling_preferences import prune_batches
from core.shared.local_datetime import datetime_to_us, format_local_iso
from core.shared.refs import new_ref
from core.shared.strict_json import canonical_json
from data.repositories.schedule_history_repo import ScheduleHistoryRepository
from data.repositories.schedule_repo import ScheduleRepository, encode_schedule_rows
from data.repositories.schedule_version_archive_repo import (
    VERSION_HEAD_FIELDS,
    ScheduleVersionArchiveRepository,
    encode_deferred_operations,
    encode_frozen_segments,
    encode_version_batches,
)

_NO_FROZEN_SEGMENTS: Tuple[FrozenExecutionSegment, ...] = ()


@dataclass(frozen=True)
class AdoptedResource:
    """A machine, operator or supplier as an adopted task records it: its permanent ref and its name.

    Taken from the facts the adoption was validated against: a run's generation facts keep each resource's archived
    ``NOT NULL`` name, which every write entry admits (``generation_resource``); a trial names each segment by whom it
    belongs to (``trial.arrangements.TrialLabels.current_resource``): actuals and kept arrangements by the draft
    admission's names (a candidate's machine or operator the admission no longer holds, deleted or rebuilt under its
    code before the draft, by its run archive's), a new slot by the names its save locked; an official plan source's
    supplier keeps the ref and label its plan stored (``Schedule`` columns, nullable) while the operation's admission
    work still names that same permanent supplier, and takes the admission's ref and name once it names another one
    (reassigned, or deleted and rebuilt under the same code; ``TrialLabels.supplier``). A task without the resource
    records neither.
    """

    ref: Optional[str]
    label: Optional[str]


NO_RESOURCE = AdoptedResource(None, None)


def generation_resource(facts, kind: str, key: Optional[str]) -> AdoptedResource:
    """One resource of a run's generation facts, read through their archive relations, under its archived name; a
    task without one (``key`` empty) has none."""
    if not key:
        return NO_RESOURCE
    return AdoptedResource(facts.entity_ref(kind, key), facts.related(RESOURCE_TABLES[kind], key)["name"])


class AdoptionLabels(TypedDict):
    """正式计划落库冻结的工序名称与版本批头映射，由候选生成归档或试调建稿准入统一构造；设备与人员名称按段归属由
    ``frozen_resource`` 与任务快照各自交出，不在这里合成全局名称表。"""

    operation_names: Mapping[int, str]
    batches: Mapping[str, Mapping[str, Any]]


def generation_adoption_labels(generation_facts) -> AdoptionLabels:
    """候选生成归档里的工序名称与批头映射，供正式版落库与版本批头共用。"""
    return {
        "operation_names": {
            op_id: row["op_type_name"] for op_id, row in generation_facts.tables["BatchOperations"].items()
        },
        "batches": {
            batch_id: {col: row[col] for col in VERSION_HEAD_FIELDS}
            for batch_id, row in generation_facts.tables["Batches"].items()
        },
    }


def archived_suppliers(capture: FactsCaptureBase) -> Dict[str, AdoptedResource]:
    """Every supplier of an admission's capture (``TrialOrigin.capture``) by supplier id: its active ref among the same
    capture's (``entity_refs``; the archive also keeps the inactive refs of batches its versions name) and stored
    ``NOT NULL`` name, which the resource and file inputs admitted when it was entered."""
    refs = capture.entity_refs
    return {
        row["supplier_id"]: AdoptedResource(refs[("supplier", row["supplier_id"])], row["name"])
        for row in capture.table("Suppliers")
    }


@dataclass(frozen=True)
class PreparedOfficialPlan:
    """One official plan ready to write: its head, the insert parameters of its batch heads, deferred operations and
    tasks (``encode_version_batches`` / ``encode_deferred_operations`` / ``encode_schedule_rows``) and its operation log,
    all without the version the write lock allocates, and the batch refs it takes into the plan (pruned from the saved
    scheduling preferences)."""

    plan_ref: str
    baseline_ref: Optional[str]
    adopted_second: datetime
    application_operator: str
    head: Dict[str, Any]
    batch_rows: Tuple[Tuple[Any, ...], ...]
    deferred_rows: Tuple[Tuple[Any, ...], ...]
    schedule_rows: Tuple[Tuple[Any, ...], ...]
    frozen_segment_rows: Tuple[Tuple[Any, ...], ...]
    relations_json: str
    critical_task_refs_json: str
    critical_edges_json: str
    batch_refs: Tuple[str, ...]
    log_action: str
    log_detail: Dict[str, Any]


@dataclass(frozen=True)
class OfficialPlanWrite:
    """What one persisted official plan wrote: the plan's identity, its task count, and the adoption and schedule
    times its ``ScheduleHistory`` head records."""

    official_plan: Dict[str, Any]
    row_count: int
    adopted_second: datetime
    schedule_time: str


def build_work_snapshot(
    *,
    operation: Mapping[str, Any],
    batch: Mapping[str, Any],
    execution: Mapping[str, Any],
    quantity_basis: str,
    op_type_ref: Optional[str],
    op_type_label: Optional[str],
    supplier: AdoptedResource,
) -> Dict[str, Any]:
    """The recorded work of one operation the new plan answers for, arranged or deferred: its type's ref and the name
    the caller's archive records for it (a trial's the one it saved at the time it chose; None where it records no
    type), its target and batch quantities and its supplier."""
    return {
        "op_type_ref": op_type_ref,
        "op_type_label": op_type_label,
        "quantity": int(execution["target_quantity"]),
        "batch_quantity": int(batch["quantity"]),
        "quantity_basis": quantity_basis,
        "quantity_reason": None,
        "supplier_id": operation["supplier_id"],
        "supplier_ref": supplier.ref,
        "supplier_label": supplier.label,
    }


def build_task_snapshot(
    *,
    operation: Mapping[str, Any],
    batch: Mapping[str, Any],
    execution: Mapping[str, Any],
    quantity_basis: str,
    op_type_ref: Optional[str],
    op_type_label: Optional[str],
    machine: AdoptedResource,
    operator: AdoptedResource,
    supplier: AdoptedResource,
) -> Dict[str, Any]:
    """One adopted task's recorded facts: its work (``build_work_snapshot``), its remaining quantity and the machine
    and operator it is arranged on."""
    remaining_raw = execution["remaining_quantity"]
    return {
        **build_work_snapshot(
            operation=operation,
            batch=batch,
            execution=execution,
            quantity_basis=quantity_basis,
            op_type_ref=op_type_ref,
            op_type_label=op_type_label,
            supplier=supplier,
        ),
        "remaining_quantity": int(remaining_raw) if remaining_raw is not None else None,
        "machine_ref": machine.ref,
        "machine_label": machine.label,
        "operator_ref": operator.ref,
        "operator_label": operator.label,
    }


def prepare_official_plan(
    *,
    prepared,
    payload,
    baseline,
    provenance: Mapping[str, Any],
    task_snapshots: Mapping[int, Mapping[str, Any]],
    deferred_reasons: Mapping[int, str],
    audit: Mapping[str, Any],
    application_operator: str,
    adopted_at: datetime,
    adoption_labels: AdoptionLabels,
    frozen_resource: Callable[[str, str], AdoptedResource],
    run_window=None,
) -> PreparedOfficialPlan:
    """``adopted_at`` is the adoption request's one reading of its clock, recorded to the second.

    ``task_snapshots`` holds, by op id, the recorded facts of every retained row (``build_task_snapshot``) and the
    recorded work of every operation left pending for material (``build_work_snapshot``).

    ``deferred_reasons`` maps each operation the stage plan leaves pending for material to its deferral reason, by op
    id: the one ``material_deferred_reasons`` the caller's adoption check holds for ``prepared`` in this transaction (a
    candidate's computed once from its run archive and proven the same as ``prepared``'s) and carries in its evidence.

    Each row's ``retention_reason`` follows the generation's one rule (``facts/retention``) over ``prepared``: its basis
    kind and the retention source its seed preparation fixed (``seeds.retention_source_by_op_id``). A candidate's saved
    reasons were checked equal to it against this same ``prepared`` (``candidate_adoption_validation``); the table pins
    execution seeds to ``report_protected``.

    ``frozen_resource(kind, key)`` names the machine or operator (``kind``) a frozen actual segment ran on, by its
    business key: a candidate its generation facts' (``generation_resource``), a trial its draft admission's
    (``TrialLabels.current_resource`` for an actual). Each retained row's own slot is named in ``task_snapshots``.

    ``run_window`` holds the dates of the run that left stage work pending.
    None means ``prepared`` is that run's own input (candidate adoption). A trial
    passes its source's recorded dates.
    """
    log_detail = dict(audit)
    action = log_detail.pop("action")
    plan_ref = new_ref()
    adopted_second = adopted_at.replace(microsecond=0)
    adopted_text = adopted_second.isoformat(timespec="seconds")

    execution_facts = prepared.execution_guard.execution_facts
    entity_refs = prepared.facts.refs
    operation_names = adoption_labels["operation_names"]
    ops_by_id = {op.id: op for op in prepared.operations}
    dispositions_by_op_id = {item["op_id"]: item for item in prepared.dispositions}

    # 候选生成与试调采用准入均已剔除结案批次行，payload.schedule_rows 即为写入新正式计划的排程行。
    retained = payload.schedule_rows
    rows = []
    frozen_segment_items = []
    version_relations = {}
    chain_tasks = []
    task_intervals = {}
    plan_start = retained[0].start_time
    plan_end = retained[0].end_time
    latest_point_end: Optional[datetime] = None
    for row in retained:
        if row.start_time < plan_start:
            plan_start = row.start_time
        if row.end_time > plan_end:
            plan_end = row.end_time
        if row.start_time == row.end_time and (latest_point_end is None or row.end_time > latest_point_end):
            latest_point_end = row.end_time
        op = ops_by_id[row.op_id]
        batch = prepared.batches[op.batch_id]
        disposition = dispositions_by_op_id[row.op_id]
        operation_ref = disposition["operation_ref"]
        snapshot = task_snapshots[row.op_id]
        basis_kind = prepared.basis_kind_by_op_id[row.op_id]
        row_retention = retention_reason(
            basis_kind,
            retention_source=prepared.seeds.retention_source_by_op_id[row.op_id],
        )
        task_ref = new_ref()
        exec_fact = execution_facts.get(row.op_id)
        rows.append(
            {
                "task_ref": task_ref,
                "op_id": row.op_id,
                "op_code": op.op_code,
                "operation_ref": operation_ref,
                "start_time": row.start_time,
                "end_time": row.end_time,
                "batch_id": op.batch_id,
                "batch_priority": batch.priority,
                "piece_id": op.piece_id,
                "seq": op.seq,
                "op_type_name": operation_names[row.op_id],
                "op_type_ref": snapshot["op_type_ref"],
                "op_type_label": snapshot["op_type_label"],
                "source": row.source,
                "setup_us": op.setup_us,
                "unit_us": op.unit_us,
                "quantity": snapshot["quantity"],
                "remaining_quantity": snapshot["remaining_quantity"],
                "batch_quantity": snapshot["batch_quantity"],
                "quantity_basis": snapshot["quantity_basis"],
                "quantity_reason": snapshot["quantity_reason"],
                "machine_id": row.machine_id,
                "machine_ref": snapshot["machine_ref"],
                "machine_label": snapshot["machine_label"],
                "operator_id": row.operator_id,
                "operator_ref": snapshot["operator_ref"],
                "operator_label": snapshot["operator_label"],
                "supplier_id": snapshot["supplier_id"],
                "supplier_ref": snapshot["supplier_ref"],
                "supplier_label": snapshot["supplier_label"],
                "retention_reason": row_retention,
                "basis_kind": basis_kind,
                **frozen_schedule_scalars(exec_fact, source=row.source, basis_kind=basis_kind),
            }
        )
        version_relations[operation_ref] = disposition["predecessor_refs"]
        frozen_raw = _NO_FROZEN_SEGMENTS if exec_fact is None else exec_fact.execution_frozen_segments
        for segment_index, (seg_start, seg_end, m_id, o_id, seg_report_ref) in enumerate(frozen_raw):
            if seg_start < plan_start:
                plan_start = seg_start
            if seg_end > plan_end:
                plan_end = seg_end
            machine, operator = frozen_resource("machine", m_id), frozen_resource("operator", o_id)
            frozen_segment_items.append(
                {
                    "operation_ref": operation_ref,
                    "segment_index": segment_index,
                    "start_us": datetime_to_us(seg_start),
                    "end_us": datetime_to_us(seg_end),
                    "machine_ref": machine.ref,
                    "machine_label": machine.label,
                    "operator_ref": operator.ref,
                    "operator_label": operator.label,
                    "report_ref": seg_report_ref,
                }
            )
        if row.source == "internal":
            history_items = tuple(
                HistorySegment(seg_start, seg_end, m_id, o_id, seg_report_ref)
                for seg_start, seg_end, m_id, o_id, seg_report_ref in frozen_raw
            )
            expanded = arrangement_segments(
                source=row.source,
                retention_reason=row_retention,
                interval=(row.start_time, row.end_time),
                machine=row.machine_id,
                operator=row.operator_id,
                history=history_items,
            )
            resource_segments = tuple((seg.start, seg.end, seg.machine, seg.operator) for seg in expanded)
        else:
            resource_segments = (
                ()
                if row.start_time == row.end_time
                else ((row.start_time, row.end_time, row.machine_id, row.operator_id),)
            )
        chain_tasks.append(
            {
                "task_ref": task_ref,
                "operation_ref": operation_ref,
                "resource_segments": resource_segments,
            }
        )
        task_intervals[task_ref] = (row.start_time, row.end_time)

    critical_task_refs, critical_edges = compute_critical_chain(
        chain_tasks,
        version_relations,
        task_intervals=task_intervals,
        operators=prepared.facts.capture.resource_facts().operators,
    )
    plan_start_time = format_local_iso(plan_start)
    plan_end_time = format_local_iso(plan_end)
    end_includes_point = int(latest_point_end == plan_end)
    material_policy = _material_policy(prepared.settings, run_window)
    deferred_op_ids = sorted(deferred_reasons)
    # 结案批次的工序全部台账完工，不会待料；新计划的批次就是保留行与待料工序所属的批次。
    version_batch_ids = sorted(
        {ops_by_id[op_id].batch_id for op_id in deferred_op_ids} | {ops_by_id[row.op_id].batch_id for row in retained}
    )
    # 批次头冻结来源归档（候选采用取受理归档，试调采用取草稿归档）的存储原文（交期按存储文本写入，回看按同一条严格
    # 规则解析原文），不取业务准备的批次模型（``prepared.batches``）。
    stored_batches = adoption_labels["batches"]
    version_batches = [
        {
            "batch_ref": entity_refs["batch", batch_id],
            "batch_id": batch_id,
            **{column: stored_batches[batch_id][column] for column in VERSION_HEAD_FIELDS},
        }
        for batch_id in version_batch_ids
    ]
    # 待料工序与排程行冻结同一份工序快照（``task_snapshots`` 里它的 ``build_work_snapshot``）；它没有排上，没有剩余
    # 数量、设备与人员。
    deferred_rows = []
    for op_id in deferred_op_ids:
        op = ops_by_id[op_id]
        snapshot = task_snapshots[op_id]
        deferred_rows.append(
            {
                "operation_ref": dispositions_by_op_id[op_id]["operation_ref"],
                "op_code": op.op_code,
                "batch_ref": entity_refs["batch", op.batch_id],
                "batch_id": op.batch_id,
                "seq": op.seq,
                "piece_id": op.piece_id,
                "op_type_name": operation_names[op_id],
                "op_type_ref": snapshot["op_type_ref"],
                "op_type_label": snapshot["op_type_label"],
                "source": op.source,
                "setup_us": op.setup_us,
                "unit_us": op.unit_us,
                "ext_us": op.ext_us,
                "quantity": snapshot["quantity"],
                "batch_quantity": snapshot["batch_quantity"],
                "quantity_basis": snapshot["quantity_basis"],
                "quantity_reason": snapshot["quantity_reason"],
                "supplier_id": snapshot["supplier_id"],
                "supplier_ref": snapshot["supplier_ref"],
                "supplier_label": snapshot["supplier_label"],
                "reason": deferred_reasons[op_id],
            }
        )

    head = {
        "plan_ref": plan_ref,
        "adopted_at": adopted_text,
        "batch_count": len(version_batches),
        "op_count": len(rows),
        "request_key": log_detail["request_key"],
        "declared_operator": log_detail["declared_operator"],
        "application_operator": application_operator,
        "reason": log_detail["reason"],
        "source_kind": provenance["source_kind"],
        "source_ref": provenance["source_ref"],
        "source_label": provenance["source_label"],
        "run_ref": provenance["run_ref"],
        "draft_ref": provenance["draft_ref"],
        "accepted_at": provenance["accepted_at"],
        "finished_at": provenance["finished_at"],
        "algorithm_json": provenance["algorithm_json"],
        "baseline_version": provenance["baseline_version"],
        "baseline_ref": provenance["baseline_ref"],
        "baseline_kind": provenance["baseline_kind"],
        "baseline_captured_at": provenance["baseline_captured_at"],
        "baseline_captured_task_count": provenance["baseline_captured_task_count"],
        "material_policy_json": canonical_json(material_policy),
        "operation_effort_json": (
            canonical_json(provenance["operation_effort"]) if provenance["operation_effort"] is not None else None
        ),
        "plan_start_time": plan_start_time,
        "plan_end_time": plan_end_time,
        "end_includes_point": end_includes_point,
    }
    log_detail.update(
        plan_ref=plan_ref,
        baseline_ref=baseline["plan_ref"],
        baseline_version=baseline["version"],
        validation="valid",
        row_count=len(rows),
        application_operator=application_operator,
        adopted_at=adopted_text,
        is_simulation=False,
        material_policy=material_policy,
        deferred_operation_refs=[row["operation_ref"] for row in deferred_rows],
    )
    return PreparedOfficialPlan(
        plan_ref=plan_ref,
        baseline_ref=baseline["plan_ref"],
        adopted_second=adopted_second,
        application_operator=application_operator,
        head=head,
        batch_rows=encode_version_batches(version_batches),
        deferred_rows=encode_deferred_operations(deferred_rows),
        schedule_rows=encode_schedule_rows(rows),
        frozen_segment_rows=encode_frozen_segments(frozen_segment_items),
        relations_json=canonical_json(version_relations),
        critical_task_refs_json=canonical_json(critical_task_refs),
        critical_edges_json=canonical_json(critical_edges),
        batch_refs=tuple(row["batch_ref"] for row in version_batches),
        log_action=action,
        log_detail=log_detail,
    )


def write_official_plan_in_tx(conn, plan: PreparedOfficialPlan) -> OfficialPlanWrite:
    """Write ``plan`` under the caller's write lock, allocating its official version via ``AUTOINCREMENT``."""
    if not conn.in_transaction:
        raise RuntimeError("Official plan persistence requires the caller's write transaction")
    history = ScheduleHistoryRepository(conn)
    # 写入顺序跟外键走：头行先写（AUTOINCREMENT 分配版本号），版本批头按版本引用头行，排程行与待料工序再按版本批头引用它；
    # 冻结历史分段引用排程行 (version, operation_ref)，因此与工艺前驱、关键链在排程行之后写入。
    version, schedule_time = history.create(plan.head)
    archive = ScheduleVersionArchiveRepository(conn)
    archive.create(version, plan.batch_rows, plan.deferred_rows)
    ScheduleRepository(conn).bulk_create(version, plan.schedule_rows)
    archive.create_post_schedule(
        version,
        frozen_segments=plan.frozen_segment_rows,
        relations_json=plan.relations_json,
        critical_task_refs_json=plan.critical_task_refs_json,
        critical_edges_json=plan.critical_edges_json,
    )
    prune_batches(conn, plan.batch_refs)
    OperationLogger(conn).info(
        "scheduler",
        plan.log_action,
        target_type="schedule",
        target_id=plan.plan_ref,
        operator=plan.application_operator,
        detail={**plan.log_detail, "version": version},
        raise_on_fail=True,
    )
    identity = {
        "plan_ref": plan.plan_ref,
        "version": version,
        "kind": "official",
        "is_current_official": True,
        "baseline_ref": plan.baseline_ref,
    }
    return OfficialPlanWrite(identity, len(plan.schedule_rows), plan.adopted_second, schedule_time)


def _material_policy(settings, run_window):
    # 排产起止日和不重排时段一起记下，从这份正式计划发起的试调按同一时段判断哪些原安排不能改。
    if run_window is None:
        # hold_window is optional in a run input; the run dates never are.
        run_window = {
            "start_date": settings["start_date"],
            "end_date": settings["end_date"],
            **({"hold_window": settings["hold_window"]} if "hold_window" in settings else {}),
        }
    return {
        "ready_check": settings["ready_check"],
        "material_strategy": settings["material_strategy"],
        **run_window,
    }
