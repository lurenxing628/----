"""Layer-0 workbench test primitives: Schedule/archive catalog, identity seeds, execution ledger, and TX observers."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pytest

from core.models.enums import DeferredOperationReason
from core.models.workbench_execution import ExecutionProjection
from core.services.execution.ledger_reader import (
    ExecutionLedgerReader,
    project_loaded_fact_map,
    project_loaded_operation,
)
from core.services.execution.projection import ReportTimeline, correction_view, execution_report_timeline
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.facts import retention
from core.services.workbench.facts.arrangement_segments import HistorySegment, arrangement_segments
from core.services.workbench.facts.gantt_graph import compute_critical_chain, frozen_process_relations
from core.services.workbench.facts.production_capture import ProductionFactsCapture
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
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository
from data.repositories.workbench_template_lineage_repo import WorkbenchTemplateLineageRepository
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection

START, END = "2026-09-09T08:00:00", "2026-09-09T09:00:00"
LEDGER_START, LEDGER_END = "2026-09-09T08:00:00", "2026-09-09T10:00:00"
NOW = datetime(2026, 9, 10, 12)
PLAN_INTENT = {"reason": "台账夹具正式计划", "declared_operator": "fixture-operator"}
STAMP = "2020-02-03 04:05:06"
_UNSET = object()
_HEAD_SELECT = ", ".join("b." + col for col in ("batch_id",) + VERSION_HEAD_FIELDS)

SEED_ROWS = {
    "OpTypes": dict(op_type_id="OT1", name="turning", category="internal", remark="op-note"),
    "Operators": dict(
        operator_id="O1",
        name="operator",
        status="active",
        max_concurrent_machines=1,
        remark="operator-note",
    ),
    "Machines": dict(machine_id="M1", name="lathe", category="precision", status="maintain", remark="machine-note"),
    "MachineOpTypes": dict(machine_id="M1", op_type_id="OT1"),
    "Suppliers": dict(
        supplier_id="S1",
        name="supplier",
        default_ext_us=280_800_000_000,
        status="inactive",
        inactive_reason="disabled",
        remark="supplier-note",
    ),
    "Parts": dict(
        part_no="P1",
        part_name="part",
        route_raw="unparsed:route",
        route_parsed="no",
        remark="part-note",
        route_confirmed_at=None,
        source_confirmed_at=None,
        hours_confirmed_at=None,
    ),
    "Materials": dict(
        material_id="MAT1",
        name="steel",
        spec="D25",
        unit="kg",
        stock_qty=12.375,
        status="inactive",
        remark="material-note",
    ),
    "WorkCalendar": dict(
        date="2026-09-09",
        day_type="workday",
        efficiency_bp=8750,
        allow_normal="no",
        allow_urgent="yes",
        remark="night",
        periods_json='[{"start":"22:30","end":"06:30","day_offset":0}]',
    ),
    "OperatorCalendar": dict(
        operator_id="O1",
        date="2026-09-09",
        day_type="workday",
        efficiency_bp=6250,
        allow_normal="yes",
        allow_urgent="no",
        remark="operator-night",
        periods_json='[{"start":"23:15","end":"07:45","day_offset":0}]',
    ),
    "Batches": dict(
        batch_id="B1",
        part_no="P1",
        part_name="historical-name",
        quantity=17,
        due_date="2026-10-01",
        priority="urgent",
        ready_status="no",
        ready_date="2026-09-15",
        remark="batch-note",
        plan_code=None,
        pinned=0,
    ),
}
RELATION_ROWS = {
    "OperatorMachine": dict(id=11, operator_id="O1", machine_id="M1", skill_level="expert", is_primary="yes"),
    "OperatorSkill": dict(id=12, operator_id="O1", op_type_id="OT1", skill_level="normal", is_primary="no"),
    "ExternalGroups": dict(
        group_id="EG1",
        part_no="P1",
        start_seq=1,
        end_seq=1,
        merge_mode="separate",
        total_us=108_000_000_000,
        supplier_id="S1",
        remark="group-note",
    ),
    "PartOperations": dict(
        id=21,
        part_no="P1",
        seq=1,
        op_type_id="OT1",
        op_type_name="original-op",
        source="external",
        supplier_id="S1",
        ext_us=108_000_000_000,
        ext_group_id="EG1",
        setup_us=None,
        unit_us=None,
        status="active",
        source_confirmed_at=None,
        hours_confirmed_at=None,
    ),
    "BatchOperations": dict(
        id=31,
        op_code="B1:1",
        batch_id="B1",
        seq=1,
        op_type_id="OT1",
        op_type_name="original-op",
        source="internal",
        machine_id="M1",
        operator_id="O1",
        supplier_id="S1",
        setup_us=2_700_000_000,
        unit_us=1_350_000_000,
        ext_us=194_400_000_000,
    ),
    "BatchMaterials": dict(
        id=51,
        batch_id="B1",
        material_id="MAT1",
        required_micro=20_750_000,
        required_rem=0,
        required_den=1,
        available_micro=4_250_000,
        available_rem=0,
        available_den=1,
        ready_status="no",
        reviewed_batch_quantity=None,
        quantity_review_required=0,
    ),
    "MachineDowntimes": dict(
        id=61,
        downtime_ref="6" * 48,
        revision=1,
        machine_id="M1",
        start_time="2026-09-12 22:00:00",
        end_time="2026-09-13 07:00:00",
        start_us=datetime_to_us(datetime(2026, 9, 12, 22)),
        end_us=datetime_to_us(datetime(2026, 9, 13, 7)),
        reason_code="maintenance",
        reason_detail="retained-detail",
        status="cancelled",
    ),
}


def current_database(path):
    """从进程级只读模板库克隆可写临时库并按产品口径打开连接。"""
    clone_schema_db(path)
    return open_test_connection(path)


def all_rows(conn):
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    return {t: [tuple(r) for r in conn.execute('SELECT * FROM "' + t + '" ORDER BY rowid')] for t in tables}


def all_table_snapshot(conn):
    schema = tuple(tuple(r) for r in conn.execute("SELECT * FROM sqlite_master ORDER BY type,name"))
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return schema, {
        t: tuple(tuple(r) for r in conn.execute('SELECT * FROM "' + t.replace('"', '""') + '" ORDER BY rowid'))
        for t in tables
    }


def typed_snapshot(conn, *, with_rowid: bool = True):
    prefix = "rowid,*" if with_rowid else "*"
    return {
        name: [
            tuple((type(v).__name__, v) for v in row)
            for row in conn.execute(f'SELECT {prefix} FROM "' + name.replace('"', '""') + '" ORDER BY rowid')
        ]
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    }


def insert_row(conn, table, payload, *, verb="INSERT"):
    cols = ", ".join('"' + col + '"' for col in payload)
    marks = ", ".join("?" for _ in payload)
    conn.execute(f'{verb} INTO "{table}" ({cols}) VALUES ({marks})', tuple(payload.values()))


def seed_resources(conn, *, relations=False):
    seeds = dict(SEED_ROWS)
    if relations:
        seeds.update(RELATION_ROWS)
    for table, values in seeds.items():
        payload = dict(values)
        cols = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
        payload.update({name: STAMP for name in ("created_at", "updated_at") if name in cols})
        assert set(payload) == cols, table
        insert_row(conn, table, payload)
    if relations:
        ensure_history_head(conn, 7, schedule_time="2026-09-09T22:30:00")
        insert_schedule_row(
            conn, 7, 31, "2026-09-09T22:30:00", "2026-09-10T06:30:00", schedule_id=41, machine_id="M1", operator_id="O1"
        )
        conn.execute("UPDATE Schedule SET created_at = ? WHERE id = 41", (STAMP,))
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.commit()


def record_template_births(conn, batch_id):
    rows = conn.execute(
        """SELECT o.id, r.ref, r.revision FROM BatchOperations o
           JOIN Batches b ON b.batch_id = o.batch_id
           JOIN PartOperations t ON t.part_no = b.part_no AND t.seq = o.seq AND t.status = 'active'
           JOIN WorkbenchEntityRefs r ON r.kind = 'template_operation' AND r.active = 1 AND r.entity_key = CAST(t.id AS TEXT)
           WHERE o.batch_id = ? ORDER BY o.seq""",
        (batch_id,),
    ).fetchall()
    refs = WorkbenchPlanIdentityRepository(conn).operation_refs_by_ids([row["id"] for row in rows])
    lineage = WorkbenchTemplateLineageRepository(conn)
    for row in rows:
        lineage.append_origin(refs[row["id"]], row["ref"], row["revision"], source_eligible=True)
    conn.commit()


def normalize_schedule_time(raw: str) -> Tuple[str, int]:
    dt = datetime.fromisoformat(raw)
    return dt.isoformat(timespec="microseconds" if dt.microsecond else "seconds"), datetime_to_us(dt)


def seed_operation(conn):
    conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('CAT-P', 'Catalog part')")
    conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('CAT-B', 'CAT-P', 1)")
    return conn.execute(
        "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_us, unit_us) VALUES ('CAT-OP', 'CAT-B', 1, 'Catalog op', 0, 0)"
    ).lastrowid


def _version_batch_refs(conn, version: int) -> Dict[str, str]:
    return {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT batch_id, batch_ref FROM ScheduleVersionBatches WHERE version = ?", (int(version),)
        )
    }


def _archive_version_batches(conn, version: int, batch_ids: Iterable[str]) -> Dict[str, str]:
    archived = _version_batch_refs(conn, version)
    missing = sorted(set(batch_ids) - set(archived))
    cur = conn.execute(
        f"""SELECT r.ref AS batch_ref, {_HEAD_SELECT} FROM Batches b
            JOIN WorkbenchEntityRefs r ON r.kind = 'batch' AND r.active = 1 AND r.entity_key = b.batch_id
            WHERE b.batch_id IN (SELECT value FROM json_each(?)) ORDER BY b.batch_id""",
        (json.dumps(missing),),
    )
    cols = [d[0] for d in cur.description]
    heads = [dict(zip(cols, row)) for row in cur.fetchall()]
    ScheduleVersionArchiveRepository(conn).create(int(version), encode_version_batches(heads), ())
    archived.update((h["batch_id"], h["batch_ref"]) for h in heads)
    return archived


def _live_operations(conn, op_ids: Iterable[int]) -> List[Dict[str, Any]]:
    ids = sorted({int(op_id) for op_id in op_ids})
    cur = conn.execute(
        """SELECT bo.id, bo.op_code, bo.batch_id, bo.seq, bo.op_type_id, bo.op_type_name, bo.source,
                  bo.setup_us, bo.unit_us, bo.ext_us, bo.supplier_id, b.quantity AS batch_quantity, r.ref AS operation_ref
           FROM BatchOperations bo JOIN Batches b ON b.batch_id = bo.batch_id
           JOIN WorkbenchPlanSourceRefs r ON r.active = 1 AND r.source_key = CAST(bo.id AS TEXT)
           WHERE bo.id IN (SELECT value FROM json_each(?))""",
        (json.dumps(ids),),
    )
    cols = [d[0] for d in cur.description]
    by_id = {int(row[0]): dict(zip(cols, row)) for row in cur.fetchall()}
    return [by_id[op_id] for op_id in ids]


def _resource_maps(
    conn, kind: str, table: str, key_col: str, keys: Iterable[str]
) -> Tuple[Dict[str, str], Dict[str, Optional[str]]]:
    unique = sorted({k for k in keys if k not in (None, "")})
    if not unique:
        return {}, {}
    kj = json.dumps(unique)
    names = {
        r[0]: r[1]
        for r in conn.execute(
            f"SELECT {key_col}, name FROM {table} WHERE {key_col} IN (SELECT value FROM json_each(?))", (kj,)
        )
    }
    refs = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT entity_key, ref FROM WorkbenchEntityRefs WHERE kind = ? AND active = 1 AND entity_key IN (SELECT value FROM json_each(?))",
            (kind, kj),
        )
    }
    return refs, names


def ensure_history_head(
    conn,
    version: int,
    *,
    plan_ref: Optional[str] = None,
    schedule_time: str = START,
    adopted_at: Optional[str] = None,
    request_key: Optional[str] = None,
    receipt_ref: Optional[str] = None,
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
            version, plan_ref, schedule_time, adopted_at, batch_count, op_count, request_key, declared_operator,
            application_operator, reason, source_kind, source_ref, source_label, run_ref, draft_ref, accepted_at,
            finished_at, algorithm_json, baseline_version, baseline_ref, baseline_kind, baseline_captured_at,
            baseline_captured_task_count, material_policy_json, plan_start_time, plan_end_time, end_includes_point, receipt_ref
        ) VALUES (?,?,?,?,?,0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)""",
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
            (receipt_ref if receipt_ref is not None else uuid.uuid4().hex),
        ),
    )
    batch_refs = _archive_version_batches(conn, int(version), {op["batch_id"] for op in deferred_ops})
    ot_refs, ot_names = _resource_maps(
        conn, "op_type", "OpTypes", "op_type_id", (op["op_type_id"] for op in deferred_ops)
    )
    s_refs, s_names = _resource_maps(
        conn, "supplier", "Suppliers", "supplier_id", (op["supplier_id"] for op in deferred_ops)
    )
    ScheduleVersionArchiveRepository(conn).create(
        int(version),
        (),
        encode_deferred_operations(
            [
                {
                    "operation_ref": op["operation_ref"],
                    "op_code": op["op_code"],
                    "batch_ref": batch_refs[op["batch_id"]],
                    "batch_id": op["batch_id"],
                    "seq": op["seq"],
                    "op_type_name": op["op_type_name"],
                    "op_type_ref": ot_refs.get(op["op_type_id"]),
                    "op_type_label": ot_names.get(op["op_type_id"]),
                    "source": op["source"],
                    "setup_us": op["setup_us"],
                    "unit_us": op["unit_us"],
                    "ext_us": op["ext_us"],
                    "quantity": op["batch_quantity"],
                    "batch_quantity": op["batch_quantity"],
                    "quantity_basis": "run_admission",
                    "supplier_id": op["supplier_id"],
                    "supplier_ref": s_refs.get(op["supplier_id"]),
                    "supplier_label": s_names.get(op["supplier_id"]),
                    "reason": DeferredOperationReason.MATERIAL_NOT_READY.value,
                }
                for op in deferred_ops
            ]
        ),
    )
    return ref


@dataclass(frozen=True)
class _ExecutionSnapshot:
    by_op_ref: Dict[str, Tuple[ExecutionProjection, ReportTimeline]]
    resource_labels: Dict[str, str]


def _load_execution_snapshot(conn, op_refs: Iterable[str]) -> _ExecutionSnapshot:
    unique_refs = list(dict.fromkeys(op_refs))
    if not unique_refs:
        return _ExecutionSnapshot(by_op_ref={}, resource_labels={})
    reader = ExecutionLedgerReader(conn, current_plan_provider=None)
    with reader.read_snapshot() as ledger:
        projections = project_loaded_fact_map(reader.load(ledger, unique_refs, include_history=False)).by_ref
        by_op_ref: Dict[str, Tuple[ExecutionProjection, ReportTimeline]] = {}
        res_refs = set()
        for op_ref, proj in projections.items():
            tl = execution_report_timeline(proj)
            by_op_ref[op_ref] = (proj, tl)
            for seg in tl.history_segments:
                if seg.actual_machine_ref is not None:
                    res_refs.add(seg.actual_machine_ref)
                if seg.actual_operator_ref is not None:
                    res_refs.add(seg.actual_operator_ref)
        labels = {row["ref"]: row["label"] for row in reader.resources(ledger, res_refs)}
    return _ExecutionSnapshot(by_op_ref=by_op_ref, resource_labels=labels)


def _frozen_segments_for_row(
    row: Dict[str, Any], row_start: datetime, timeline: ReportTimeline, labels: Dict[str, str]
) -> List[Dict[str, Any]]:
    if row["basis_kind"] == "execution_seed":
        selected = () if int(row["is_point_event"]) == 1 else timeline.history_segments
    else:
        selected = tuple(seg for seg in timeline.history_segments if seg.end <= row_start)
    items: List[Dict[str, Any]] = []
    for seg in selected:
        if seg.actual_machine_ref is None or seg.actual_operator_ref is None:
            continue
        items.append(
            {
                "operation_ref": row["operation_ref"],
                "segment_index": len(items),
                "start_us": datetime_to_us(seg.start),
                "end_us": datetime_to_us(seg.end),
                "machine_ref": seg.actual_machine_ref,
                "machine_label": labels[seg.actual_machine_ref],
                "operator_ref": seg.actual_operator_ref,
                "operator_label": labels[seg.actual_operator_ref],
                "report_ref": seg.report_ref,
            }
        )
    return items


def sync_history_from_schedule(conn, version: int, *, execution_snapshot: Optional[_ExecutionSnapshot] = None) -> None:
    ver = int(version)
    cur = conn.execute(
        """SELECT version, op_id, task_ref, operation_ref, start_time, end_time, start_us, end_us, is_point_event,
                  batch_id, seq, op_type_name, machine_ref, machine_label,
                  operator_ref, operator_label, source, retention_reason, basis_kind
           FROM Schedule WHERE version = ? ORDER BY start_us ASC, id ASC""",
        (ver,),
    )
    cols = [d[0] for d in cur.description]
    s_rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    archive_repo = ScheduleVersionArchiveRepository(conn)
    existing_frozen: Dict[str, List[Dict[str, Any]]] = {}
    for frow in archive_repo.list_frozen_segments(ver):
        existing_frozen.setdefault(frow["operation_ref"], []).append(frow)
    batch_count = len(_version_batch_refs(conn, ver))
    for tbl in ("ScheduleFrozenSegments", "ScheduleVersionRelations", "ScheduleCriticalChain"):
        conn.execute(f"DELETE FROM {tbl} WHERE version = ?", (ver,))
    batch_json = json.dumps(sorted({r["batch_id"] for r in s_rows}))
    op_cur = conn.execute(
        """SELECT bo.*, r.ref AS operation_ref FROM BatchOperations bo
           JOIN WorkbenchPlanSourceRefs r ON r.active = 1 AND r.source_key = CAST(bo.id AS TEXT)
           WHERE bo.batch_id IN (SELECT value FROM json_each(?))""",
        (batch_json,),
    )
    op_cols = [d[0] for d in op_cur.description]
    operations, refs = {}, {}
    for raw in op_cur:
        d = dict(zip(op_cols, raw))
        op_id = int(d["id"])
        refs[op_id] = d.pop("operation_ref")
        operations[op_id] = d
    relations = frozen_process_relations(operations, refs)
    intervals = {r["task_ref"]: row_interval(r) for r in s_rows}
    tasks, frozen_items, version_relations = [], [], {}
    for r in s_rows:
        t_ref, op_ref, iv = r["task_ref"], r["operation_ref"], intervals[r["task_ref"]]
        version_relations[op_ref] = relations[op_ref]
        if r["source"] == "internal":
            if op_ref in existing_frozen:
                op_frozen = existing_frozen[op_ref]
            elif execution_snapshot is not None and op_ref in execution_snapshot.by_op_ref:
                op_frozen = _frozen_segments_for_row(
                    r, iv[0], execution_snapshot.by_op_ref[op_ref][1], execution_snapshot.resource_labels
                )
            else:
                op_frozen = []
            frozen_items.extend(op_frozen)
            hist = tuple(
                HistorySegment(
                    us_to_datetime(i["start_us"]),
                    us_to_datetime(i["end_us"]),
                    i["machine_ref"],
                    i["operator_ref"],
                    i["report_ref"],
                )
                for i in op_frozen
            )
            exp = arrangement_segments(
                source="internal",
                retention_reason=r["retention_reason"],
                interval=iv,
                machine=r["machine_ref"],
                operator=r["operator_ref"],
                history=hist,
            )
            res_segs = tuple((s.start, s.end, s.machine, s.operator) for s in exp)
        else:
            res_segs = () if iv[0] == iv[1] else ((iv[0], iv[1], r["machine_ref"], r["operator_ref"]),)
        tasks.append({"task_ref": t_ref, "operation_ref": op_ref, "resource_segments": res_segs})
    ops_by_ref = {
        r[0]: {"status": r[1], "max_concurrent_machines": r[2]}
        for r in conn.execute(
            "SELECT r.ref, o.status, o.max_concurrent_machines FROM Operators o JOIN WorkbenchEntityRefs r ON r.active = 1 AND r.kind = 'operator' AND r.entity_key = o.operator_id"
        )
    }
    crit_refs, crit_edges = compute_critical_chain(
        tasks, version_relations, task_intervals=intervals, operators=ops_by_ref
    )
    min_s = min([int(r["start_us"]) for r in s_rows] + [int(i["start_us"]) for i in frozen_items])
    max_e = max([int(r["end_us"]) for r in s_rows] + [int(i["end_us"]) for i in frozen_items])
    end_pt = 1 if any(int(r["end_us"]) == max_e and int(r["is_point_event"]) == 1 for r in s_rows) else 0
    conn.execute(
        "UPDATE ScheduleHistory SET batch_count=?, op_count=?, plan_start_time=?, plan_end_time=?, end_includes_point=? WHERE version=?",
        (batch_count, len(s_rows), us_to_iso(min_s), us_to_iso(max_e), end_pt, ver),
    )
    archive_repo.create_post_schedule(
        ver,
        frozen_segments=encode_frozen_segments(frozen_items),
        relations_json=canonical_json(version_relations),
        critical_task_refs_json=canonical_json(crit_refs),
        critical_edges_json=canonical_json(crit_edges),
    )


def insert_schedule_rows(
    conn, version: int, items: Iterable[Dict[str, Any]], *, quantity_basis: str = "run_admission"
) -> List[str]:
    item_list = list(items)
    if not item_list:
        return []
    ensure_history_head(conn, int(version), schedule_time=item_list[0]["start_time"])
    op_ids = sorted({int(it["op_id"]) for it in item_list})
    cur = conn.execute(
        """SELECT bo.id AS op_id, bo.op_code, bo.batch_id, bo.seq, bo.op_type_id, bo.op_type_name,
                  bo.source, bo.setup_us, bo.unit_us, bo.machine_id, bo.operator_id, bo.supplier_id,
                  b.priority AS batch_priority, b.quantity AS batch_quantity, r.ref AS operation_ref
           FROM BatchOperations bo JOIN Batches b ON b.batch_id = bo.batch_id
           JOIN WorkbenchPlanSourceRefs r ON r.active = 1 AND r.source_key = CAST(bo.id AS TEXT)
           WHERE bo.id IN (SELECT value FROM json_each(?))""",
        (json.dumps(op_ids),),
    )
    op_cols = [d[0] for d in cur.description]
    ops_by_id = {int(r[0]): dict(zip(op_cols, r)) for r in cur.fetchall()}
    ot_ids = [o["op_type_id"] for o in ops_by_id.values() if o["op_type_id"] not in (None, "")]
    m_ids, o_ids, s_ids = [], [], []
    for it in item_list:
        op = ops_by_id[int(it["op_id"])]
        m = it.get("machine_id", op["machine_id"] if op["source"] == "internal" else None)
        o = it.get("operator_id", op["operator_id"] if op["source"] == "internal" else None)
        s = it.get("supplier_id", op["supplier_id"] if op["source"] == "external" else None)
        if m not in (None, ""):
            m_ids.append(m)
        if o not in (None, ""):
            o_ids.append(o)
        if s not in (None, ""):
            s_ids.append(s)
    ot_refs, ot_names = _resource_maps(conn, "op_type", "OpTypes", "op_type_id", ot_ids)
    m_refs, m_names = _resource_maps(conn, "machine", "Machines", "machine_id", m_ids)
    o_refs, o_names = _resource_maps(conn, "operator", "Operators", "operator_id", o_ids)
    s_refs, s_names = _resource_maps(conn, "supplier", "Suppliers", "supplier_id", s_ids)
    exec_snap = _load_execution_snapshot(conn, (o["operation_ref"] for o in ops_by_id.values()))
    params, task_refs = [], []
    for it in item_list:
        op_id = int(it["op_id"])
        op = ops_by_id[op_id]
        src = op["source"]
        s_iso, s_us = normalize_schedule_time(it["start_time"])
        e_iso, e_us = normalize_schedule_time(it["end_time"])
        t_ref = it["task_ref"] if it.get("task_ref") is not None else new_ref()
        task_refs.append(t_ref)
        ot_id = op["op_type_id"]
        ot_ref = it["op_type_ref"] if "op_type_ref" in it else (ot_refs.get(ot_id) if ot_id not in (None, "") else None)
        ot_lbl = (
            it["op_type_label"]
            if "op_type_label" in it
            else (ot_names.get(ot_id, op["op_type_name"]) if ot_id not in (None, "") else op["op_type_name"])
        )
        m_id = it["machine_id"] if "machine_id" in it else (op["machine_id"] if src == "internal" else None)
        o_id = it["operator_id"] if "operator_id" in it else (op["operator_id"] if src == "internal" else None)
        s_id = it["supplier_id"] if "supplier_id" in it else (op["supplier_id"] if src == "external" else None)
        bqty = op["batch_quantity"]
        qty = it.get("quantity", bqty)
        bkind = it.get("basis_kind", "planned")
        rreason = (
            it["retention_reason"]
            if "retention_reason" in it
            else retention.retention_reason(bkind, retention_source=retention.RetentionSource.NONE)
        )
        proj, tl = exec_snap.by_op_ref[op["operation_ref"]]
        rem = (
            it["remaining_quantity"]
            if "remaining_quantity" in it
            else (
                0
                if bkind == "execution_seed"
                else (proj.remaining_quantity if proj.reports and proj.remaining_quantity is not None else qty)
            )
        )
        sel_r = (tl.positive_segments or tl.segments) if bkind == "execution_seed" else ()
        pause = (
            tl.open_pause_ref
            if (
                src == "internal"
                and bkind == "planned"
                and rreason != "wip_continuation"
                and proj.execution_state not in ("unreported", "complete")
            )
            else None
        )
        cont_ref = (
            tl.open_segment.report.report_ref
            if (
                src == "internal"
                and bkind == "planned"
                and rreason == "wip_continuation"
                and tl.open_segment is not None
            )
            else None
        )
        first_act = (
            datetime_to_us(tl.first_actual_start)
            if src == "internal" and bkind != "execution_seed" and tl.first_actual_start is not None
            else None
        )
        params.append(
            (
                it.get("id"),
                int(version),
                t_ref,
                op_id,
                op["op_code"],
                op["operation_ref"],
                s_iso,
                e_iso,
                s_us,
                e_us,
                int(s_us == e_us),
                op["batch_id"],
                op["batch_priority"],
                int(op["seq"]),
                op["op_type_name"],
                ot_ref,
                ot_lbl,
                src,
                op["setup_us"],
                op["unit_us"],
                qty,
                rem,
                bqty,
                it.get("quantity_basis", quantity_basis),
                m_id,
                m_refs.get(m_id) if m_id not in (None, "") else None,
                m_names.get(m_id) if m_id not in (None, "") else None,
                o_id,
                o_refs.get(o_id) if o_id not in (None, "") else None,
                o_names.get(o_id) if o_id not in (None, "") else None,
                s_id,
                s_refs.get(s_id) if s_id not in (None, "") else None,
                s_names.get(s_id) if s_id not in (None, "") else None,
                rreason,
                bkind,
                sel_r[0].report.report_ref if sel_r else None,
                sel_r[-1].report.report_ref if sel_r else None,
                pause,
                cont_ref,
                first_act,
            )
        )
    _archive_version_batches(conn, int(version), {o["batch_id"] for o in ops_by_id.values()})
    conn.executemany(
        """INSERT INTO Schedule (
            id, version, task_ref, op_id, op_code, operation_ref, start_time, end_time, start_us, end_us, is_point_event,
            batch_id, batch_priority, seq, op_type_name, op_type_ref, op_type_label, source, setup_us, unit_us,
            quantity, remaining_quantity, batch_quantity, quantity_basis, machine_id, machine_ref, machine_label,
            operator_id, operator_ref, operator_label, supplier_id, supplier_ref, supplier_label, retention_reason, basis_kind,
            entry_report_ref, exit_report_ref, pause_ref, continuation_report_ref, first_actual_start_us
        ) VALUES ("""
        + ",".join("?" for _ in range(40))
        + ")",
        params,
    )
    sync_history_from_schedule(conn, int(version), execution_snapshot=exec_snap)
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
    item: Dict[str, Any] = {"op_id": op_id, "start_time": start_time, "end_time": end_time}
    for k, v in (("id", schedule_id), ("task_ref", task_ref)):
        if v is not None:
            item[k] = v
    for k, v in (("machine_id", machine_id), ("operator_id", operator_id), ("supplier_id", supplier_id)):
        if v is not _UNSET:
            item[k] = v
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
    rows = conn.execute(
        f"SELECT id, start_time, end_time, machine_id, operator_id FROM Schedule WHERE {clause}",
        (int(version), *tuple(params)),
    ).fetchall()
    if not rows:
        return
    m_refs, m_names = (
        _resource_maps(conn, "machine", "Machines", "machine_id", [machine_id])
        if machine_id not in (_UNSET, None, "")
        else ({}, {})
    )
    o_refs, o_names = (
        _resource_maps(conn, "operator", "Operators", "operator_id", [operator_id])
        if operator_id not in (_UNSET, None, "")
        else ({}, {})
    )
    for r_id, cs, ce, _cm, _co in rows:
        s_iso, s_us = normalize_schedule_time(cs if start_time is _UNSET else start_time)
        e_iso, e_us = normalize_schedule_time(ce if end_time is _UNSET else end_time)
        sets = ["start_time=?", "end_time=?", "start_us=?", "end_us=?", "is_point_event=?"]
        vals: List[Any] = [s_iso, e_iso, s_us, e_us, int(s_us == e_us)]
        if machine_id is not _UNSET:
            sets.extend(["machine_id=?", "machine_ref=?", "machine_label=?"])
            vals.extend(
                [
                    machine_id,
                    m_refs.get(machine_id) if machine_id not in (None, "") else None,
                    m_names.get(machine_id) if machine_id not in (None, "") else None,
                ]
            )
        if operator_id is not _UNSET:
            sets.extend(["operator_id=?", "operator_ref=?", "operator_label=?"])
            vals.extend(
                [
                    operator_id,
                    o_refs.get(operator_id) if operator_id not in (None, "") else None,
                    o_names.get(operator_id) if operator_id not in (None, "") else None,
                ]
            )
        vals.append(r_id)
        conn.execute("UPDATE Schedule SET " + ", ".join(sets) + " WHERE id = ?", vals)
    if sync_history:
        sync_history_from_schedule(conn, int(version))


def official_plan_ref(conn, version):
    return conn.execute("SELECT plan_ref FROM ScheduleHistory WHERE version=?", (version,)).fetchone()[0]


def publish_official_plan(conn, version, rows, *, adopted_at=LEDGER_START, deferred_op_ids=(), hold_window=None):
    cand_ref, run_ref = format(0xC0000000 + version, "048x"), format(0xA0000000 + version, "048x")
    req_key = "fixture-plan-adopt-" + format(version, "04d")
    prev = conn.execute("SELECT max(version) FROM ScheduleHistory WHERE version<?", (version,)).fetchone()[0]
    b_ref = official_plan_ref(conn, prev) if prev is not None else None
    b_cnt = (
        conn.execute("SELECT COUNT(*) FROM Schedule WHERE version=?", (prev,)).fetchone()[0] if prev is not None else 0
    )
    times = [r[k] for r in rows for k in ("start_time", "end_time")]
    material_policy: Dict[str, Any] = {
        "ready_check": True,
        "material_strategy": "strict",
        "start_date": min(times)[:10],
        "end_date": max(times)[:10],
    }
    if hold_window is not None:
        material_policy["start_date"] = min(material_policy["start_date"], hold_window["start"][:10])
        material_policy["end_date"] = max(material_policy["end_date"], hold_window["end"][:10])
        material_policy["hold_window"] = hold_window
    plan_ref = ensure_history_head(
        conn,
        version,
        schedule_time=adopted_at,
        adopted_at=adopted_at,
        request_key=req_key,
        declared_operator=PLAN_INTENT["declared_operator"],
        application_operator="local-os-user",
        reason=PLAN_INTENT["reason"],
        source_ref=cand_ref,
        source_label="方案 1",
        run_ref=run_ref,
        accepted_at=adopted_at,
        finished_at=adopted_at,
        baseline_version=prev,
        baseline_ref=b_ref,
        baseline_kind="admission_official",
        baseline_captured_at=adopted_at,
        baseline_captured_task_count=b_cnt,
        material_policy=material_policy,
        deferred_op_ids=deferred_op_ids,
    )
    insert_schedule_rows(conn, version, rows)
    return plan_ref


class LedgerCase:
    def __init__(self, conn):
        self.conn = conn
        self.ledger = ExecutionLedgerService(conn)
        self.writer = WorkbenchProductionReportService(conn, clock=lambda: NOW, actor_provider=lambda: "local-os-user")
        self.count, self.op_id = 0, 0

    def op(self, code="OP1", *, seq=1, batch="B1"):
        return self.conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) VALUES (?,?,?,'T1','Turning','internal',0,0)",
            (code, batch, seq),
        ).lastrowid

    def plan(self, version, ids, *, start=LEDGER_START, end=LEDGER_END, hold_window=None):
        publish_official_plan(
            self.conn,
            version,
            [{"op_id": i, "machine_id": "M1", "operator_id": "O1", "start_time": start, "end_time": end} for i in ids],
            hold_window=hold_window,
        )
        self.conn.commit()

    def plan_ref(self, version):
        return official_plan_ref(self.conn, version)

    def task(self, version, op_id):
        return self.conn.execute(
            "SELECT task_ref FROM Schedule WHERE version=? AND op_id=?", (version, op_id)
        ).fetchone()[0]

    def ref(self, kind, key):
        return self.conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1", (kind, key)
        ).fetchone()[0]

    def task_projection(self, task_ref):
        with self.ledger.read_snapshot() as scope:
            task = self.ledger.repo.task_headers([task_ref])[task_ref]
            facts = self.ledger.load(
                scope, [task["operation_ref"]], comparison_task_refs={task["operation_ref"]: task_ref}
            )
            return project_loaded_operation(facts, task["operation_ref"])

    def report_projection(self, report_ref):
        with self.ledger.read_snapshot() as scope:
            header = self.ledger.repo.report_header(report_ref=report_ref)
            assert header is not None
            op_ref = header["operation_ref"]
            proj = project_loaded_fact_map(self.ledger.load(scope, [op_ref], include_history=False)).by_ref[op_ref]
        return next(r for r in proj.reports if r.report_ref == report_ref)

    def report_history(self, report_ref):
        with self.ledger.read_snapshot() as scope:
            op_ref = self.ledger.repo.report_header(report_ref=report_ref)["operation_ref"]
            facts = self.ledger.load(scope, [op_ref])
            view = correction_view(project_loaded_operation(facts, op_ref), facts["reports"][op_ref])
        return next(r for r in view["reports"] if r["report_ref"] == report_ref)

    def values(self, quantity=1, **patch):
        return {
            "actual_start": LEDGER_START,
            "actual_end": LEDGER_END,
            "completed_quantity": quantity,
            "effective_processing_hours": 1.5,
            "actual_machine_ref": self.ref("machine", "M1"),
            "actual_operator_ref": self.ref("operator", "O1"),
            "remark": "",
            **patch,
        }

    def external_values(self, quantity=1, **patch):
        return {
            "actual_start": LEDGER_START,
            "actual_end": LEDGER_END,
            "completed_quantity": quantity,
            "remark": "",
            **patch,
        }

    def expected_summary(self, task_ref):
        with self.ledger.read_snapshot() as scope:
            task = self.ledger.repo.task_headers([task_ref]).get(task_ref)
            if task is None:
                return {
                    "task_ref": task_ref,
                    "execution_state": "unreported",
                    "active_report_count": 0,
                    "known_completed_quantity": 0,
                    "unknown_quantity_count": 0,
                    "open_pause_ref": None,
                }
            facts = self.ledger.load(
                scope, [task["operation_ref"]], comparison_task_refs={task["operation_ref"]: task_ref}
            )
            proj = project_loaded_operation(facts, task["operation_ref"])
        return {
            "task_ref": task_ref,
            "execution_state": proj.execution_state,
            "active_report_count": len(proj.reports),
            "known_completed_quantity": proj.known_completed_quantity,
            "unknown_quantity_count": proj.unknown_record_count,
            "open_pause_ref": None if proj.open_pause is None else proj.open_pause.pause_ref,
        }

    def command(self, action, ref, payload, *, key=None, preview_admitter=None):
        self.count += 1
        actual_payload = payload
        if action == "create" and isinstance(payload, dict) and "expected_summary" not in payload:
            actual_payload = {**payload, "expected_summary": self.expected_summary(ref)}
        return self.writer.execute(
            action,
            ref,
            actual_payload,
            request_key=key or f"ledger-command-{self.count:08d}",
            preview_admitter=preview_admitter,
        )


@pytest.fixture(name="ledger_case")
def ledger_case(tmp_path):
    conn = current_database(tmp_path / "execution-ledger.sqlite")
    conn.executescript(
        "BEGIN;"
        "INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning');"
        "INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe');"
        "INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1');"
        "INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator');"
        "INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1');"
        "INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part');"
        "INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B1','P1',10);"
        "COMMIT;"
    )
    case = LedgerCase(conn)
    case.op_id = case.op()
    case.plan(1, [case.op_id])
    yield case
    conn.close()


def plan_rows(conn, version):
    return ProductionFactsCapture(conn).active_chassis_scope(version).plan_rows


def operation_rows(conn):
    return ProductionFactsCapture(conn).index("BatchOperations", "id")
