"""Real candidate decoding respects stage dates and never splits quantities itself."""

from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.material import stage_availability
from core.services.material.stage_availability import MaterialReadiness, MaterialRelease, covers_quantity
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_result import project_preflight_public_data
from tests.workbench.preflight_support import in_memory_checks
from tests.workbench.run_compute_support import compute_run, prepare_run_input, unchanged
from tests.workbench.run_compute_support import run_case as _run_case  # noqa: F401


def add_requirement(case, second, arrivals):
    case.conn.execute("DELETE FROM WorkbenchCalendarDefaults")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    operation_ref = case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(second),)).fetchone()[0]
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", "B1")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({"removed_keys": [], "rows": [{
            "row_key": None, "material_ref": case.ref("material", "STEEL"), "required_quantity": 3,
            "available_quantity": 0, "operation_ref": operation_ref, "arrivals": arrivals}]}))


def material_tables(case):
    return {name: [dict(row) for row in case.conn.execute("SELECT * FROM " + name)] for name in (
        "BatchMaterials", "BatchMaterialArrivals", "BatchMaterialStages",
        "BatchOperations", "BatchExternalContexts")}


def material_release(tables):
    return MaterialRelease.from_tables(MaterialReadiness.from_tables(tables), tables)


def test_stage_arrivals_wait_at_use_operation_in_all_real_candidates(run_case):
    case = run_case
    second = case.operation(seq=2)
    add_requirement(case, second, [{"arrival_date": "2026-09-10", "quantity": 1}, {"arrival_date": "2026-09-11", "quantity": 2}])
    settings = case.settings(material_strategy="stage")
    result = unchanged(case, lambda: compute_run(case.conn, settings, case.projections()))
    assert result.state == "complete"
    assert result.candidates
    for candidate in result.candidates:
        rows = {row.op_id: row for row in candidate.payload.schedule_rows}
        assert rows[case.op_id].start_time == datetime(2026, 9, 9, 8, 30)
        assert rows[second].start_time == datetime(2026, 9, 11, 8, 30)
    strict = prepare_run_input(case.conn, case.settings(material_strategy="strict"), case.projections())
    assert {row["material_ready_date"] for row in strict.dispositions} == {"2026-09-11"}
    assert case.conn.execute("SELECT quantity FROM Batches WHERE batch_id='B1'").fetchone()[0] == 3
    release = material_release(material_tables(case))
    readiness = release.readiness
    batch = dict(case.conn.execute("SELECT * FROM Batches WHERE batch_id='B1'").fetchone())
    requirement = readiness.requirements["B1"][0]
    op1 = {"id": case.op_id, "seq": 1, "piece_id": None}
    op2 = {"id": second, "seq": 2, "piece_id": None}
    with patch.object(stage_availability, "arrival_day", wraps=stage_availability.arrival_day) as parse_day, \
            patch.object(stage_availability, "sorted", wraps=sorted, create=True) as sort_rows:
        assert [release.operation_release(batch, op, "stage") for op in (op2, op1, op2, op1)] == [
            "2026-09-11", "1900-01-01", "2026-09-11", "1900-01-01"]
        assert release.operation_release(batch, op1, "strict") == "2026-09-11"
        assert release.operation_release(batch, op2, "strict") == "2026-09-11"
        assert readiness.readiness_state(batch, "2026-09-10") == ("partial", [])
        assert readiness.available(requirement, "2026-09-10") == Decimal(1)
        assert readiness.available(requirement, "2026-09-11") == Decimal(3)
        assert release.splittable_quantity(batch, "2026-09-10") == 1
        assert parse_day.call_count == 2
        assert sum(not call.kwargs for call in sort_rows.call_args_list) == 1


def test_missing_later_material_only_allows_earlier_stage_and_quantity_change_requires_review(run_case):
    case = run_case
    second = case.operation(seq=2)
    add_requirement(case, second, [])
    data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings(material_strategy="stage"),
        material_day=date.today().isoformat(),
        evaluated_at=datetime(2026, 9, 10, 12),
    ))
    assert [row["status"] for row in data["tasks"]] == ["eligible", "skipped"]
    prepared = prepare_run_input(case.conn, case.settings(material_strategy="stage"), case.projections())
    assert sorted(prepared.presets) == [case.op_id]
    with pytest.raises(CandidateRunInputError):
        prepare_run_input(case.conn, case.settings(material_strategy="strict"), case.projections())
    tables = material_tables(case)
    requirement = tables["BatchMaterials"][0]
    tables["BatchMaterialArrivals"] = [{"requirement_id": requirement["id"], "arrival_date": "bad-day", "quantity": 1}]
    release = material_release(tables)
    batch = {"batch_id": "B1", "quantity": 3}
    op1 = {"id": case.op_id, "seq": 1, "piece_id": None}
    op2 = {"id": second, "seq": 2, "piece_id": None}
    assert release.operation_release(batch, op1, "stage") == "1900-01-01"
    with pytest.raises(WorkbenchCommandRejected, match="到料日期"):
        release.operation_release(batch, op2, "stage")
    assert release.operation_release(batch, op1, "stage") == "1900-01-01"
    earlier = dict(requirement, id=requirement["id"] + 1)
    tables["BatchMaterials"] = [earlier, requirement]
    with pytest.raises(WorkbenchCommandRejected, match="到料日期"):
        material_release(tables).operation_release(batch, op1, "strict")
    tables["BatchMaterials"] = [dict(requirement, available_qty=3)]
    stocked = MaterialReadiness.from_tables(tables)
    assert stocked.release(tables["BatchMaterials"][0]) == "1900-01-01"
    with pytest.raises(WorkbenchCommandRejected, match="到料日期"):
        stocked.available(tables["BatchMaterials"][0], "2026-09-10")
    from core.services.workbench.batch.service import WorkbenchBatchService

    batch_ref = case.ref("batch", "B1")
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        svc = WorkbenchBatchService(case.conn)
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=batch_ref,
        )
        svc.apply_prepared(svc.preparation(scope).prepare("update", {"fields": {"quantity": 4}}, ref=batch_ref))
    with pytest.raises(CandidateRunInputError):
        prepare_run_input(case.conn, case.settings(material_strategy="stage"), case.projections())


def test_merged_material_facts_keep_cross_piece_sequence_and_decimal_boundaries():
    batch = {"batch_id": "B1", "quantity": 3}
    first = {"id": 1, "batch_id": "B1", "required_qty": 0.1 + 0.2, "available_qty": 0, "ready_status": "no",
             "reviewed_batch_quantity": 3, "quantity_review_required": 0}
    second = dict(first, id=2, required_qty=0.3)
    context = {"group_id": 1, "group_ref": "group-one", "start_sequence": 3,
               "end_sequence": 6, "merge_mode": "merged", "supplier_id": "S1", "total_us": 172_800_000_000}
    tables = {
        "BatchMaterials": [first, second],
        "BatchMaterialStages": [{"requirement_id": 1, "operation_id": 5}, {"requirement_id": 2, "operation_id": 6}],
        "BatchMaterialArrivals": [
            {"requirement_id": 1, "arrival_date": "2026-09-10", "quantity": 0.1},
            {"requirement_id": 1, "arrival_date": "2026-09-10", "quantity": 0.2},
            {"requirement_id": 2, "arrival_date": "2026-09-11", "quantity": 0.3}],
        "BatchOperations": [{"id": number, "batch_id": "B1", "seq": number, "piece_id": 7 if number == 3 else None}
                            for number in (5, 3, 6)] + [{"id": 99, "batch_id": "OTHER", "seq": 1, "piece_id": None}],
        "BatchExternalContexts": [dict(context, operation_id=number, group_id=number) for number in (5, 3, 6)]
                                 + [{"operation_id": 99, "merge_mode": "merged"}],
    }
    release = material_release(tables)
    assert [
        release.operation_release(batch, op, "stage")
        for op in (
            {"id": 6, "seq": 6, "piece_id": None},
            {"id": 2, "seq": 2, "piece_id": None},
            {"id": 3, "seq": 3, "piece_id": 7},
        )
    ] == ["2026-09-11", "1900-01-01", "2026-09-11"]
    assert release.operation_release(batch, {"id": 1, "seq": 1, "piece_id": None}, "strict") == "2026-09-11"
    assert release.splittable_quantity(batch, "2026-09-11") == 3
    assert release.readiness.available(first, "2026-09-10") == Decimal("0.3")
    assert covers_quantity(Decimal("0.3"), Decimal(str(0.1 + 0.2)))
    tables["BatchMaterialStages"][0] = {"requirement_id": 1, "operation_id": 3}
    with pytest.raises(WorkbenchCommandRejected, match="单件分支"):
        material_release(tables).operation_release(batch, {"id": 3, "seq": 3, "piece_id": 7}, "stage")
    nothing = MaterialReadiness(requirements=(), arrivals=())
    assert MaterialRelease(nothing, stages=(), operations=(), contexts=()).operation_release(
        batch, {"id": 1, "seq": 1, "piece_id": None}, "stage") == "1900-01-01"


def test_strict_release_reuses_stage_problems_cache_and_keeps_cold_first_error_short_circuit():
    batch = {"batch_id": "B1", "quantity": 3}
    req1 = {"id": 1, "batch_id": "B1", "required_qty": 3, "available_qty": 3, "ready_status": "yes",
            "reviewed_batch_quantity": 3, "quantity_review_required": 0}
    req2 = {"id": 2, "batch_id": "B1", "required_qty": 3, "available_qty": 3, "ready_status": "yes",
            "reviewed_batch_quantity": 3, "quantity_review_required": 0}
    valid_tables = {
        "BatchMaterials": [req1, req2],
        "BatchMaterialArrivals": [],
        "BatchMaterialStages": [{"requirement_id": 1, "operation_id": 10}, {"requirement_id": 2, "operation_id": 20}],
        "BatchOperations": [
            {"id": 10, "batch_id": "B1", "seq": 1, "piece_id": None},
            {"id": 20, "batch_id": "B1", "seq": 2, "piece_id": None},
        ],
        "BatchExternalContexts": [],
    }
    op1 = {"id": 10, "seq": 1, "piece_id": None}
    warm = material_release(valid_tables)
    assert warm.stage_problems("B1") == ()
    with patch.object(stage_availability, "stage_target_problem", wraps=stage_availability.stage_target_problem) as spy:
        assert warm.operation_release(batch, op1, "stage") == "1900-01-01"
        assert warm.operation_release(batch, op1, "strict") == "1900-01-01"
        assert warm.splittable_quantity(batch, "2026-09-10") == 3
        assert spy.call_count == 0

    # Cold path: first requirement is foreign, second is piece -> short-circuits at first requirement without scanning second.
    bad_tables = {
        **valid_tables,
        "BatchOperations": [
            {"id": 10, "batch_id": "OTHER", "seq": 1, "piece_id": None},
            {"id": 20, "batch_id": "B1", "seq": 2, "piece_id": "P1"},
        ],
    }
    cold = material_release(bad_tables)
    with patch.object(stage_availability, "stage_target_problem", wraps=stage_availability.stage_target_problem) as spy:
        with pytest.raises(WorkbenchCommandRejected, match="不属于当前批次"):
            cold.operation_release(batch, op1, "strict")
        assert spy.call_count == 1
        with pytest.raises(WorkbenchCommandRejected, match="不属于当前批次"):
            cold.splittable_quantity(batch, "2026-09-10")
        assert spy.call_count == 2

    # Warm path with cached problems: reuses first cached problem without rescanning.
    warm_bad = material_release(bad_tables)
    problems = warm_bad.stage_problems("B1")
    assert len(problems) == 2
    with patch.object(stage_availability, "stage_target_problem", wraps=stage_availability.stage_target_problem) as spy:
        with pytest.raises(WorkbenchCommandRejected, match="不属于当前批次"):
            warm_bad.operation_release(batch, op1, "strict")
        with pytest.raises(WorkbenchCommandRejected, match="不属于当前批次"):
            warm_bad.operation_release(batch, op1, "stage")
        assert spy.call_count == 0


def test_all_review_required_batch_preserves_ready_check():
    batch = {"batch_id": "B1", "part_no": "P1", "quantity": 5, "ready_status": "no"}
    # 全待复核 (NULL, 1) 批次必须识别 material_review_required，不掉入普通未齐套分支；ready_check=False 仍放行。
    pending_tables = {
        "Batches": [batch],
        "BatchOperations": [{"id": 10, "batch_id": "B1", "seq": 1, "piece_id": None, "source": "internal"}],
        "BatchExternalContexts": [],
        "BatchMaterials": [{
            "id": 3, "batch_id": "B1", "required_qty": 5, "available_qty": 5, "ready_status": "yes",
            "reviewed_batch_quantity": None, "quantity_review_required": 1,
        }],
        "BatchMaterialStages": [],
        "BatchMaterialArrivals": [],
        "Machines": [], "MachineOpTypes": [], "Operators": [], "OperatorMachine": [],
        "OperatorSkill": [], "OpTypes": [], "Suppliers": [], "WorkbenchSupplierOpTypes": [],
        "WorkbenchOperatorProfiles": [],
    }
    checks = in_memory_checks(pending_tables)
    status, problems = checks.availability.readiness_state(batch, "2026-09-10")
    assert status is None and [p["code"] for p in problems] == ["material_review_required"]
    assert [row["code"] for row in checks.readiness(batch, "2026-09-10")] == ["material_review_required"]
    op_issues, op_day = checks.operation_readiness(
        batch, pending_tables["BatchOperations"][0], {"ready_check": True, "material_strategy": "strict", "end_date": "2026-09-20"}
    )
    assert op_day is None and [row["code"] for row in op_issues] == ["material_review_required"]
    assert checks.operation_readiness(
        batch, pending_tables["BatchOperations"][0], {"ready_check": False, "material_strategy": "strict", "end_date": "2026-09-20"}
    ) == ([], None)


def test_real_quantity_change_and_partial_review_save_preserve_reviewed_row_status(run_case):
    from core.models.workbench_batch_material import material_row_key
    from core.services.workbench.batch.service import WorkbenchBatchService
    from core.services.workbench.dashboard.material_views import project_batch_material_view
    from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository

    case = run_case
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件'),('ALUM','铝材','件')")
    case.conn.commit()
    batch_ref = case.ref("batch", "B1")
    steel_ref = case.ref("material", "STEEL")
    alum_ref = case.ref("material", "ALUM")

    def _scope():
        return BatchFactScope(
            BatchFacts(case.conn, material_day="2026-09-10"),
            command=True,
            mode="single_instance",
            target_ref=batch_ref,
        )

    # 1. 经正式服务建立 2 项已核对物料需求（批量 3）。
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            _scope(),
            batch_ref,
            normalize_material_changes(
                {
                    "removed_keys": [],
                    "rows": [
                        {"row_key": None, "material_ref": steel_ref, "required_quantity": 3, "available_quantity": 3, "operation_ref": None},
                        {"row_key": None, "material_ref": alum_ref, "required_quantity": 3, "available_quantity": 3, "operation_ref": None},
                    ],
                }
            ),
        )
    # 2. 经正式服务把批量改为 5：两项物料同步进入待复核 (NULL, 1)。
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        svc = WorkbenchBatchService(case.conn)
        svc.apply_prepared(svc.preparation(_scope()).prepare("update", {"fields": {"quantity": 5}}, ref=batch_ref))
    # 3. 仅核对保存第 1 项（5/5），第 2 项保持待复核。
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            _scope(),
            batch_ref,
            normalize_material_changes(
                {
                    "removed_keys": [],
                    "rows": [
                        {
                            "row_key": material_row_key(batch_ref, 1),
                            "material_ref": steel_ref,
                            "required_quantity": 5,
                            "available_quantity": 5,
                            "operation_ref": None,
                        }
                    ],
                }
            ),
        )

    source_repo = DashboardSourceRepository(case.conn)
    req_rows = source_repo.table("BatchMaterials")
    arr_rows = source_repo.table("BatchMaterialArrivals")
    availability = MaterialReadiness(requirements=req_rows, arrivals=arr_rows)
    by_material = {
        row["material_id"]: row
        for row in source_repo.rows_in("Materials", "material_id", [row["material_id"] for row in req_rows])
    }
    stored_batch = source_repo.active_batch_by_ref(batch_ref)
    assert stored_batch is not None
    diagnosis = availability.readiness_diagnostics(stored_batch, "2026-09-10")
    batch_status, requirements = project_batch_material_view(stored_batch, availability, by_material, diagnosis)
    assert batch_status is None and diagnosis["status"] is None
    assert [p["code"] for p in diagnosis["batch_problems"]] == ["material_review_required"]
    by_mat = {row["business_code"]: row for row in requirements}
    assert (by_mat["STEEL"]["ready_status"], by_mat["STEEL"]["available_quantity"]) == ("yes", 5.0)
    assert (by_mat["ALUM"]["ready_status"], by_mat["ALUM"]["available_quantity"]) == (None, None)
