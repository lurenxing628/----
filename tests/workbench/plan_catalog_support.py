"""Real-schema fixtures and self-sufficient ScheduleHistory/Schedule helpers; no app startup."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core.models.enums import DeferredOperationReason
from core.models.workbench_execution import ExecutionProjection
from core.services.execution.ledger_reader import ExecutionLedgerReader, project_loaded_fact_map
from core.services.execution.projection import ReportTimeline, execution_report_timeline
from core.services.workbench.facts import retention
from core.services.workbench.facts.arrangement_segments import HistorySegment, arrangement_segments
from core.services.workbench.facts.gantt_graph import compute_critical_chain, frozen_process_relations
from core.shared.local_datetime import datetime_to_us, row_interval, us_to_datetime, us_to_iso
from core.shared.refs import new_ref
from core.shared.strict_json import canonical_json
from data.repositories.schedule_version_archive_repo import (
    VERSION_HEAD_FIELDS,
    ScheduleVersionArchiveRepository,
    encode_deferred_operations,
    encode_frozen_segments,
    encode_version_batches,
)

START = "2026-09-09T08:00:00"
END = "2026-09-09T09:00:00"
_UNSET = object()
# 版本批次头从活表 Batches 冻结的列（存储原文），与正式落库同一份字段清单。
_HEAD_SELECT = ", ".join("b." + column for column in ("batch_id",) + VERSION_HEAD_FIELDS)


def normalize_schedule_time(raw: str) -> Tuple[str, int]:
    dt = datetime.fromisoformat(raw)
    return dt.isoformat(timespec="microseconds" if dt.microsecond else "seconds"), datetime_to_us(dt)


def seed_operation(conn):
    conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('CAT-P', 'Catalog part')")
    conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('CAT-B', 'CAT-P', 1)")
    return conn.execute(
        "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_us, unit_us) "
        "VALUES ('CAT-OP', 'CAT-B', 1, 'Catalog op', 0, 0)"
    ).lastrowid


def _version_batch_refs(conn, version: int) -> Dict[str, str]:
    return {
        r[0]: r[1]
        for r in conn.execute("SELECT batch_id, batch_ref FROM ScheduleVersionBatches WHERE version = ?", (int(version),))
    }


def _archive_version_batches(conn, version: int, batch_ids: Iterable[str]) -> Dict[str, str]:
    """补齐这一版的版本批次头：``batch_ids`` 里尚未登记的批次按此刻活表原文写入（生产在发布事务里一次写全），
    已登记的保持发布时的冻结值。返回这一版全部批次号到批次永久编号。"""
    archived = _version_batch_refs(conn, version)
    missing = sorted(set(batch_ids) - set(archived))
    cursor = conn.execute(
        f"""SELECT r.ref AS batch_ref, {_HEAD_SELECT}
           FROM Batches b
           JOIN WorkbenchEntityRefs r ON r.kind = 'batch' AND r.active = 1 AND r.entity_key = b.batch_id
           WHERE b.batch_id IN (SELECT value FROM json_each(?))
           ORDER BY b.batch_id""",
        (json.dumps(missing),),
    )
    cols = [d[0] for d in cursor.description]
    heads = [dict(zip(cols, row)) for row in cursor.fetchall()]
    ScheduleVersionArchiveRepository(conn).create(int(version), encode_version_batches(heads), ())
    archived.update((head["batch_id"], head["batch_ref"]) for head in heads)
    return archived


def _live_operations(conn, op_ids: Iterable[int]) -> List[Dict[str, Any]]:
    ids = sorted({int(op_id) for op_id in op_ids})
    cursor = conn.execute(
        """SELECT bo.id, bo.op_code, bo.batch_id, bo.seq, bo.piece_id, bo.op_type_id, bo.op_type_name, bo.source,
                  bo.setup_us, bo.unit_us, bo.ext_us, bo.supplier_id, b.quantity AS batch_quantity,
                  r.ref AS operation_ref
           FROM BatchOperations bo
           JOIN Batches b ON b.batch_id = bo.batch_id
           JOIN WorkbenchPlanSourceRefs r
             ON r.active = 1 AND r.source_key = CAST(bo.id AS TEXT)
           WHERE bo.id IN (SELECT value FROM json_each(?))""",
        (json.dumps(ids),),
    )
    cols = [d[0] for d in cursor.description]
    by_id = {int(row[0]): dict(zip(cols, row)) for row in cursor.fetchall()}
    return [by_id[op_id] for op_id in ids]


def ensure_history_head(
    conn,
    version: int,
    *,
    plan_ref: Optional[str] = None,
    schedule_time: str = START,
    adopted_at: Optional[str] = None,
    request_key: Optional[str] = None,
    declared_operator: Optional[str] = None,
    application_operator: Optional[str] = None,
    reason: Optional[str] = None,
    source_ref: Optional[str] = None,
    source_label: Optional[str] = None,
    run_ref: Any = _UNSET,
    accepted_at: Optional[str] = None,
    finished_at: Optional[str] = None,
    baseline_version: Optional[int] = None,
    baseline_ref: Optional[str] = None,
    baseline_kind: Optional[str] = None,
    baseline_captured_at: Optional[str] = None,
    baseline_captured_task_count: int = 0,
    material_policy: Optional[Dict[str, Any]] = None,
    deferred_op_ids: Iterable[int] = (),
) -> str:
    """新建正式版本头行；``deferred_op_ids`` 是本版待料工序（活表工序主键），与它们所在批次的版本批次头一起写入
    版本归档。夹具没有排产处置行可判原因，延后原因统一记为物料未齐（生产按
    ``facts.preflight_dependencies.material_deferred_reasons`` 从处置问题判定）。"""
    existing = conn.execute("SELECT plan_ref FROM ScheduleHistory WHERE version = ?", (int(version),)).fetchone()
    if existing is not None:
        return str(existing[0])
    ref = plan_ref if plan_ref is not None else new_ref()
    adopted_iso, _ = normalize_schedule_time(adopted_at if adopted_at is not None else schedule_time)
    src_ref = source_ref if source_ref is not None else new_ref()
    resolved_run_ref = new_ref() if run_ref is _UNSET else run_ref
    b_kind = baseline_kind if baseline_kind is not None else "admission_official"
    b_captured_at = baseline_captured_at if baseline_captured_at is not None else (accepted_at or adopted_iso)
    policy_json = canonical_json(
        material_policy
        if material_policy is not None
        else {
            "ready_check": True,
            "material_strategy": "strict",
            "start_date": adopted_iso[:10],
            "end_date": adopted_iso[:10],
        }
    )
    deferred_ops = _live_operations(conn, deferred_op_ids)
    conn.execute(
        """INSERT INTO ScheduleHistory (
            version, plan_ref, schedule_time, adopted_at, batch_count, op_count,
            request_key, declared_operator, application_operator, reason,
            source_kind, source_ref, source_label, run_ref, draft_ref, accepted_at, finished_at,
            algorithm_json, baseline_version, baseline_ref, baseline_kind, baseline_captured_at,
            baseline_captured_task_count, material_policy_json,
            plan_start_time, plan_end_time, end_includes_point
        ) VALUES (
            ?, ?, ?, ?, ?, 0,
            ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?,
            ?, ?, 0
        )""",
        (
            int(version),
            ref,
            schedule_time,
            adopted_iso,
            len({op["batch_id"] for op in deferred_ops}),
            request_key,
            declared_operator,
            application_operator,
            reason,
            "candidate_adoption",
            src_ref,
            source_label,
            resolved_run_ref,
            None,
            accepted_at,
            finished_at,
            None,
            baseline_version,
            baseline_ref,
            b_kind,
            b_captured_at,
            int(baseline_captured_task_count),
            policy_json,
            adopted_iso,
            adopted_iso,
        ),
    )
    batch_refs = _archive_version_batches(conn, int(version), {op["batch_id"] for op in deferred_ops})
    # 待料工序按发布时的同一份工序快照冻结：工种与供应商的永久编号和名称、执行目标量（无报工时整批或分件 1 件）。
    ot_refs, ot_names = _resource_maps(conn, "op_type", "OpTypes", "op_type_id", (op["op_type_id"] for op in deferred_ops))
    s_refs, s_names = _resource_maps(conn, "supplier", "Suppliers", "supplier_id", (op["supplier_id"] for op in deferred_ops))
    ScheduleVersionArchiveRepository(conn).create(
        int(version),
        (),
        encode_deferred_operations([
            {
                "operation_ref": op["operation_ref"],
                "op_code": op["op_code"],
                "batch_ref": batch_refs[op["batch_id"]],
                "batch_id": op["batch_id"],
                "seq": op["seq"],
                "piece_id": op["piece_id"],
                "op_type_name": op["op_type_name"],
                "op_type_ref": ot_refs.get(op["op_type_id"]),
                "op_type_label": ot_names.get(op["op_type_id"]),
                "source": op["source"],
                "setup_us": op["setup_us"],
                "unit_us": op["unit_us"],
                "ext_us": op["ext_us"],
                "quantity": 1 if op["piece_id"] is not None else op["batch_quantity"],
                "batch_quantity": op["batch_quantity"],
                "quantity_basis": "run_admission",
                "quantity_reason": None,
                "supplier_id": op["supplier_id"],
                "supplier_ref": s_refs.get(op["supplier_id"]),
                "supplier_label": s_names.get(op["supplier_id"]),
                "reason": DeferredOperationReason.MATERIAL_NOT_READY.value,
            }
            for op in deferred_ops
        ]),
    )
    return ref


@dataclass(frozen=True)
class _ExecutionSnapshot:
    by_op_ref: Dict[str, Tuple[ExecutionProjection, ReportTimeline]]
    resource_labels: Dict[str, str]


def _load_execution_snapshot(conn, op_refs: Iterable[str]) -> _ExecutionSnapshot:
    """按中立台账读取路径一次装载工序的执行投影、报工时间线与实际资源标签。"""
    unique_refs = list(dict.fromkeys(op_refs))
    if not unique_refs:
        return _ExecutionSnapshot(by_op_ref={}, resource_labels={})
    reader = ExecutionLedgerReader(conn, current_plan_provider=None)
    with reader.read_snapshot() as ledger:
        loaded = reader.load(ledger, unique_refs, include_history=False)
        projections = project_loaded_fact_map(loaded).by_ref
        by_op_ref: Dict[str, Tuple[ExecutionProjection, ReportTimeline]] = {}
        resource_refs = set()
        for op_ref, projection in projections.items():
            timeline = execution_report_timeline(projection)
            by_op_ref[op_ref] = (projection, timeline)
            for seg in timeline.history_segments:
                if seg.actual_machine_ref is not None:
                    resource_refs.add(seg.actual_machine_ref)
                if seg.actual_operator_ref is not None:
                    resource_refs.add(seg.actual_operator_ref)
        resource_labels = {
            row["ref"]: row["label"]
            for row in reader.resources(ledger, resource_refs)
        }
    return _ExecutionSnapshot(by_op_ref=by_op_ref, resource_labels=resource_labels)


def _frozen_segments_for_row(
    row: Dict[str, Any],
    row_start: datetime,
    timeline: ReportTimeline,
    resource_labels: Dict[str, str],
) -> List[Dict[str, Any]]:
    """按 ``timeline.history_segments`` 生成单条本厂排程行的 ``ScheduleFrozenSegments`` 归档行，
    人机永久编号与名称严格取报工实际资源。"""
    if row["basis_kind"] == "execution_seed":
        selected = () if int(row["is_point_event"]) == 1 else timeline.history_segments
    else:
        selected = tuple(seg for seg in timeline.history_segments if seg.end <= row_start)
    op_ref = row["operation_ref"]
    items: List[Dict[str, Any]] = []
    for seg in selected:
        if seg.actual_machine_ref is None or seg.actual_operator_ref is None:
            continue
        items.append(
            {
                "operation_ref": op_ref,
                "segment_index": len(items),
                "start_us": datetime_to_us(seg.start),
                "end_us": datetime_to_us(seg.end),
                "machine_ref": seg.actual_machine_ref,
                "machine_label": resource_labels[seg.actual_machine_ref],
                "operator_ref": seg.actual_operator_ref,
                "operator_label": resource_labels[seg.actual_operator_ref],
                "report_ref": seg.report_ref,
            }
        )
    return items


def _build_plan_archive_artifacts(
    conn,
    s_rows,
    *,
    existing_frozen_by_op: Dict[str, List[Dict[str, Any]]],
    execution_snapshot: Optional[_ExecutionSnapshot] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]], List[str], List[Dict[str, Any]]]:
    batch_ids = sorted({r["batch_id"] for r in s_rows})
    batch_json = json.dumps(batch_ids)
    batches = {
        r[0]: {"quantity": r[1]}
        for r in conn.execute(
            "SELECT batch_id, quantity FROM Batches WHERE batch_id IN (SELECT value FROM json_each(?))",
            (batch_json,),
        )
    }
    op_cursor = conn.execute(
        """SELECT bo.*, r.ref AS operation_ref
           FROM BatchOperations bo
           JOIN WorkbenchPlanSourceRefs r
             ON r.active = 1 AND r.source_key = CAST(bo.id AS TEXT)
           WHERE bo.batch_id IN (SELECT value FROM json_each(?))""",
        (batch_json,),
    )
    col_names = [d[0] for d in op_cursor.description]
    operations: Dict[int, Dict[str, Any]] = {}
    refs: Dict[int, str] = {}
    for raw_row in op_cursor:
        op_dict = dict(zip(col_names, raw_row))
        op_id = int(op_dict["id"])
        refs[op_id] = op_dict.pop("operation_ref")
        operations[op_id] = op_dict
    relations = frozen_process_relations(operations, batches, refs)
    intervals = {r["task_ref"]: row_interval(r) for r in s_rows}

    tasks = []
    frozen_segment_items: List[Dict[str, Any]] = []
    version_relations: Dict[str, List[str]] = {}
    for r in s_rows:
        t_ref = r["task_ref"]
        op_ref = r["operation_ref"]
        version_relations[op_ref] = relations[op_ref]
        interval = intervals[t_ref]
        if r["source"] == "internal":
            if op_ref in existing_frozen_by_op:
                op_frozen = existing_frozen_by_op[op_ref]
            elif execution_snapshot is not None and op_ref in execution_snapshot.by_op_ref:
                op_frozen = _frozen_segments_for_row(
                    r,
                    interval[0],
                    execution_snapshot.by_op_ref[op_ref][1],
                    execution_snapshot.resource_labels,
                )
            else:
                op_frozen = []
            frozen_segment_items.extend(op_frozen)
            history_items = tuple(
                HistorySegment(
                    us_to_datetime(item["start_us"]),
                    us_to_datetime(item["end_us"]),
                    item["machine_ref"],
                    item["operator_ref"],
                    item["report_ref"],
                )
                for item in op_frozen
            )
            expanded = arrangement_segments(
                source="internal",
                retention_reason=r["retention_reason"],
                interval=interval,
                machine=r["machine_ref"],
                operator=r["operator_ref"],
                history=history_items,
            )
            resource_segments = tuple((seg.start, seg.end, seg.machine, seg.operator) for seg in expanded)
        elif interval[0] == interval[1]:
            resource_segments = ()
        else:
            resource_segments = ((interval[0], interval[1], r["machine_ref"], r["operator_ref"]),)
        tasks.append({
            "task_ref": t_ref,
            "operation_ref": op_ref,
            "resource_segments": resource_segments,
        })
    operators_by_ref = {
        row[0]: {"status": row[1], "max_concurrent_machines": row[2]}
        for row in conn.execute(
            """SELECT r.ref, o.status, o.max_concurrent_machines
               FROM Operators o
               JOIN WorkbenchEntityRefs r
                 ON r.active = 1 AND r.kind = 'operator' AND r.entity_key = o.operator_id"""
        )
    }
    critical_task_refs, critical_edges = compute_critical_chain(
        tasks, version_relations, task_intervals=intervals, operators=operators_by_ref
    )
    return frozen_segment_items, version_relations, critical_task_refs, critical_edges


def sync_history_from_schedule(
    conn,
    version: int,
    *,
    execution_snapshot: Optional[_ExecutionSnapshot] = None,
) -> None:
    ver = int(version)
    cursor = conn.execute(
        """SELECT version, op_id, task_ref, operation_ref, start_time, end_time, start_us, end_us, is_point_event,
                  batch_id, piece_id, seq, op_type_name, machine_ref, machine_label,
                  operator_ref, operator_label, source, retention_reason, basis_kind
           FROM Schedule
           WHERE version = ?
           ORDER BY start_us ASC, id ASC""",
        (ver,),
    )
    cols = [d[0] for d in cursor.description]
    s_rows = [dict(zip(cols, row)) for row in cursor.fetchall()]
    archive_repo = ScheduleVersionArchiveRepository(conn)
    existing_frozen_by_op: Dict[str, List[Dict[str, Any]]] = {}
    for frow in archive_repo.list_frozen_segments(ver):
        existing_frozen_by_op.setdefault(frow["operation_ref"], []).append(frow)
    # 与正式落库一致：批次数是这一版的版本批次头行数（排程行与待料工序都按外键引用它们）。
    batch_count = len(_version_batch_refs(conn, ver))
    conn.execute("DELETE FROM ScheduleFrozenSegments WHERE version = ?", (ver,))
    conn.execute("DELETE FROM ScheduleVersionRelations WHERE version = ?", (ver,))
    conn.execute("DELETE FROM ScheduleCriticalChain WHERE version = ?", (ver,))
    frozen_items, version_relations, critical_task_refs, critical_edges = _build_plan_archive_artifacts(
        conn,
        s_rows,
        existing_frozen_by_op=existing_frozen_by_op,
        execution_snapshot=execution_snapshot,
    )
    min_start_us = min([int(r["start_us"]) for r in s_rows] + [int(item["start_us"]) for item in frozen_items])
    max_end_us = max([int(r["end_us"]) for r in s_rows] + [int(item["end_us"]) for item in frozen_items])
    end_includes_point = 1 if any(int(r["end_us"]) == max_end_us and int(r["is_point_event"]) == 1 for r in s_rows) else 0
    conn.execute(
        """UPDATE ScheduleHistory
           SET batch_count = ?, op_count = ?, plan_start_time = ?, plan_end_time = ?,
               end_includes_point = ?
           WHERE version = ?""",
        (
            batch_count,
            len(s_rows),
            us_to_iso(min_start_us),
            us_to_iso(max_end_us),
            end_includes_point,
            ver,
        ),
    )
    archive_repo.create_post_schedule(
        ver,
        frozen_segments=encode_frozen_segments(frozen_items),
        relations_json=canonical_json(version_relations),
        critical_task_refs_json=canonical_json(critical_task_refs),
        critical_edges_json=canonical_json(critical_edges),
    )


def _resource_maps(conn, kind: str, table: str, key_col: str, keys: Iterable[str]) -> Tuple[Dict[str, str], Dict[str, Optional[str]]]:
    unique_keys = sorted({k for k in keys if k not in (None, "")})
    if not unique_keys:
        return {}, {}
    keys_json = json.dumps(unique_keys)
    names = {
        r[0]: r[1]
        for r in conn.execute(
            f"SELECT {key_col}, name FROM {table} WHERE {key_col} IN (SELECT value FROM json_each(?))",
            (keys_json,),
        )
    }
    refs = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT entity_key, ref FROM WorkbenchEntityRefs "
            "WHERE kind = ? AND active = 1 AND entity_key IN (SELECT value FROM json_each(?))",
            (kind, keys_json),
        )
    }
    return refs, names


def insert_schedule_rows(
    conn,
    version: int,
    items: Iterable[Dict[str, Any]],
    *,
    quantity_basis: str = "run_admission",
) -> List[str]:
    item_list = list(items)
    if not item_list:
        return []
    first_start = item_list[0]["start_time"]
    ensure_history_head(conn, int(version), schedule_time=first_start)
    op_ids = sorted({int(item["op_id"]) for item in item_list})
    op_cursor = conn.execute(
        """SELECT bo.id AS op_id, bo.op_code, bo.batch_id, bo.piece_id, bo.seq, bo.op_type_id, bo.op_type_name,
                  bo.source, bo.setup_us, bo.unit_us, bo.machine_id, bo.operator_id, bo.supplier_id,
                  b.priority AS batch_priority, b.quantity AS batch_quantity,
                  r.ref AS operation_ref
           FROM BatchOperations bo
           JOIN Batches b ON b.batch_id = bo.batch_id
           JOIN WorkbenchPlanSourceRefs r
             ON r.active = 1 AND r.source_key = CAST(bo.id AS TEXT)
           WHERE bo.id IN (SELECT value FROM json_each(?))""",
        (json.dumps(op_ids),),
    )
    op_cols = [d[0] for d in op_cursor.description]
    ops_by_id = {int(row[0]): dict(zip(op_cols, row)) for row in op_cursor.fetchall()}

    op_type_ids = [op["op_type_id"] for op in ops_by_id.values() if op["op_type_id"] not in (None, "")]
    machine_ids: List[str] = []
    operator_ids: List[str] = []
    supplier_ids: List[str] = []
    for item in item_list:
        op = ops_by_id[int(item["op_id"])]
        src = op["source"]
        m_id = item["machine_id"] if "machine_id" in item else (op["machine_id"] if src == "internal" else None)
        o_id = item["operator_id"] if "operator_id" in item else (op["operator_id"] if src == "internal" else None)
        s_id = item["supplier_id"] if "supplier_id" in item else (op["supplier_id"] if src == "external" else None)
        if m_id not in (None, ""):
            machine_ids.append(m_id)
        if o_id not in (None, ""):
            operator_ids.append(o_id)
        if s_id not in (None, ""):
            supplier_ids.append(s_id)

    ot_refs, ot_names = _resource_maps(conn, "op_type", "OpTypes", "op_type_id", op_type_ids)
    m_refs, m_names = _resource_maps(conn, "machine", "Machines", "machine_id", machine_ids)
    o_refs, o_names = _resource_maps(conn, "operator", "Operators", "operator_id", operator_ids)
    s_refs, s_names = _resource_maps(conn, "supplier", "Suppliers", "supplier_id", supplier_ids)

    execution_snapshot = _load_execution_snapshot(
        conn, (op["operation_ref"] for op in ops_by_id.values())
    )

    params: List[Tuple[Any, ...]] = []
    task_refs: List[str] = []
    for item in item_list:
        op_id = int(item["op_id"])
        op = ops_by_id[op_id]
        source = op["source"]
        start_iso, start_us = normalize_schedule_time(item["start_time"])
        end_iso, end_us = normalize_schedule_time(item["end_time"])
        is_point = 1 if start_us == end_us else 0
        t_ref = item["task_ref"] if "task_ref" in item and item["task_ref"] is not None else new_ref()
        task_refs.append(t_ref)
        ot_id = op["op_type_id"]
        ot_ref = (
            item["op_type_ref"]
            if "op_type_ref" in item
            else (ot_refs.get(ot_id) if ot_id not in (None, "") else None)
        )
        ot_label = (
            item["op_type_label"]
            if "op_type_label" in item
            else (ot_names.get(ot_id, op["op_type_name"]) if ot_id not in (None, "") else op["op_type_name"])
        )

        m_id = item["machine_id"] if "machine_id" in item else (op["machine_id"] if source == "internal" else None)
        o_id = item["operator_id"] if "operator_id" in item else (op["operator_id"] if source == "internal" else None)
        s_id = item["supplier_id"] if "supplier_id" in item else (op["supplier_id"] if source == "external" else None)

        m_ref = m_refs.get(m_id) if m_id not in (None, "") else None
        m_label = m_names.get(m_id) if m_id not in (None, "") else None
        o_ref = o_refs.get(o_id) if o_id not in (None, "") else None
        o_label = o_names.get(o_id) if o_id not in (None, "") else None
        s_ref = s_refs.get(s_id) if s_id not in (None, "") else None
        s_label = s_names.get(s_id) if s_id not in (None, "") else None

        batch_qty = op["batch_quantity"]
        default_qty = (1 if op["piece_id"] is not None else batch_qty) if batch_qty is not None else None
        qty = item["quantity"] if "quantity" in item else default_qty
        q_basis = item["quantity_basis"] if "quantity_basis" in item else quantity_basis
        q_reason = item["quantity_reason"] if "quantity_reason" in item else None
        basis_kind = item["basis_kind"] if "basis_kind" in item else "planned"
        retention_reason = (
            item["retention_reason"]
            if "retention_reason" in item
            else retention.retention_reason(basis_kind, retention_source=retention.RetentionSource.NONE)
        )
        projection, timeline = execution_snapshot.by_op_ref[op["operation_ref"]]
        if "remaining_quantity" in item:
            rem_qty = item["remaining_quantity"]
        elif basis_kind == "execution_seed":
            rem_qty = 0
        elif projection.reports and projection.remaining_quantity is not None:
            rem_qty = projection.remaining_quantity
        else:
            rem_qty = qty
        if basis_kind == "execution_seed":
            selected_reports = timeline.positive_segments or timeline.segments
            entry_report_ref = selected_reports[0].report.report_ref if selected_reports else None
            exit_report_ref = selected_reports[-1].report.report_ref if selected_reports else None
        else:
            entry_report_ref = None
            exit_report_ref = None
        pause_ref = (
            timeline.open_pause_ref
            if (
                source == "internal"
                and basis_kind == "planned"
                and retention_reason != "wip_continuation"
                and projection.execution_state not in ("unreported", "complete")
            )
            else None
        )
        first_actual_start_us = (
            datetime_to_us(timeline.first_actual_start)
            if source == "internal" and basis_kind != "execution_seed" and timeline.first_actual_start is not None
            else None
        )
        sched_id = item["id"] if "id" in item else None

        params.append(
            (
                sched_id,
                int(version),
                t_ref,
                op_id,
                op["op_code"],
                op["operation_ref"],
                start_iso,
                end_iso,
                start_us,
                end_us,
                is_point,
                op["batch_id"],
                op["batch_priority"],
                op["piece_id"],
                int(op["seq"]),
                op["op_type_name"],
                ot_ref,
                ot_label,
                source,
                op["setup_us"],
                op["unit_us"],
                qty,
                rem_qty,
                batch_qty,
                q_basis,
                q_reason,
                m_id,
                m_ref,
                m_label,
                o_id,
                o_ref,
                o_label,
                s_id,
                s_ref,
                s_label,
                retention_reason,
                basis_kind,
                entry_report_ref,
                exit_report_ref,
                pause_ref,
                first_actual_start_us,
            )
        )

    # 与正式落库同序：先写这些行所在批次的版本批次头，排程行再按 (version, batch_id) 外键引用它们。
    _archive_version_batches(conn, int(version), {op["batch_id"] for op in ops_by_id.values()})
    conn.executemany(
        """INSERT INTO Schedule (
            id, version, task_ref, op_id, op_code, operation_ref,
            start_time, end_time, start_us, end_us, is_point_event,
            batch_id, batch_priority, piece_id, seq,
            op_type_name, op_type_ref, op_type_label,
            source, setup_us, unit_us,
            quantity, remaining_quantity, batch_quantity, quantity_basis, quantity_reason,
            machine_id, machine_ref, machine_label,
            operator_id, operator_ref, operator_label,
            supplier_id, supplier_ref, supplier_label,
            retention_reason, basis_kind,
            entry_report_ref, exit_report_ref, pause_ref, first_actual_start_us
        ) VALUES (
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?,
            ?, ?,
            ?, ?, ?, ?
        )""",
        params,
    )
    sync_history_from_schedule(conn, int(version), execution_snapshot=execution_snapshot)
    return task_refs


def insert_schedule_row(
    conn,
    version: int,
    op_id: int,
    start_time: str,
    end_time: str,
    *,
    schedule_id: Optional[int] = None,
    task_ref: Optional[str] = None,
    machine_id: Any = _UNSET,
    operator_id: Any = _UNSET,
    supplier_id: Any = _UNSET,
) -> str:
    item: Dict[str, Any] = {
        "op_id": op_id,
        "start_time": start_time,
        "end_time": end_time,
    }
    if schedule_id is not None:
        item["id"] = schedule_id
    if task_ref is not None:
        item["task_ref"] = task_ref
    if machine_id is not _UNSET:
        item["machine_id"] = machine_id
    if operator_id is not _UNSET:
        item["operator_id"] = operator_id
    if supplier_id is not _UNSET:
        item["supplier_id"] = supplier_id
    return insert_schedule_rows(conn, version, [item])[0]


def update_schedule_rows(
    conn,
    version: int,
    *,
    where: str = "",
    params: Iterable[Any] = (),
    start_time: Any = _UNSET,
    end_time: Any = _UNSET,
    machine_id: Any = _UNSET,
    operator_id: Any = _UNSET,
    sync_history: bool = True,
) -> None:
    clause = f"version = ? AND ({where})" if where else "version = ?"
    query_params = (int(version), *tuple(params))
    rows = conn.execute(
        f"SELECT id, start_time, end_time, machine_id, operator_id FROM Schedule WHERE {clause}",
        query_params,
    ).fetchall()
    if not rows:
        return
    m_refs, m_names = (
        _resource_maps(conn, "machine", "Machines", "machine_id", [machine_id])
        if machine_id is not _UNSET and machine_id not in (None, "")
        else ({}, {})
    )
    o_refs, o_names = (
        _resource_maps(conn, "operator", "Operators", "operator_id", [operator_id])
        if operator_id is not _UNSET and operator_id not in (None, "")
        else ({}, {})
    )
    updates: List[Tuple[Any, ...]] = []
    for r_id, cur_start, cur_end, cur_m, cur_o in rows:
        s_iso, s_us = normalize_schedule_time(cur_start if start_time is _UNSET else start_time)
        e_iso, e_us = normalize_schedule_time(cur_end if end_time is _UNSET else end_time)
        is_point = 1 if s_us == e_us else 0
        if machine_id is _UNSET:
            m_val = cur_m
            keep_m = True
        else:
            m_val = machine_id
            keep_m = False
        if operator_id is _UNSET:
            o_val = cur_o
            keep_o = True
        else:
            o_val = operator_id
            keep_o = False
        updates.append((s_iso, e_iso, s_us, e_us, is_point, r_id, keep_m, m_val, keep_o, o_val))

    for s_iso, e_iso, s_us, e_us, is_point, r_id, keep_m, m_val, keep_o, o_val in updates:
        sets = ["start_time = ?", "end_time = ?", "start_us = ?", "end_us = ?", "is_point_event = ?"]
        vals: List[Any] = [s_iso, e_iso, s_us, e_us, is_point]
        if not keep_m:
            m_ref = m_refs.get(m_val) if m_val not in (None, "") else None
            m_label = m_names.get(m_val) if m_val not in (None, "") else None
            sets.extend(["machine_id = ?", "machine_ref = ?", "machine_label = ?"])
            vals.extend([m_val, m_ref, m_label])
        if not keep_o:
            o_ref = o_refs.get(o_val) if o_val not in (None, "") else None
            o_label = o_names.get(o_val) if o_val not in (None, "") else None
            sets.extend(["operator_id = ?", "operator_ref = ?", "operator_label = ?"])
            vals.extend([o_val, o_ref, o_label])
        vals.append(r_id)
        conn.execute("UPDATE Schedule SET " + ", ".join(sets) + " WHERE id = ?", vals)

    if sync_history:
        sync_history_from_schedule(conn, int(version))


def history(
    conn,
    version: int,
    *,
    op_id: Optional[int] = None,
    time: str = START,
    baseline_version: Optional[int] = None,
    baseline_ref: Optional[str] = None,
) -> str:
    plan_ref = ensure_history_head(
        conn,
        version,
        schedule_time=time,
        baseline_version=baseline_version,
        baseline_ref=baseline_ref,
    )
    if op_id is not None:
        insert_schedule_row(conn, version, op_id, START, END)
    return plan_ref
