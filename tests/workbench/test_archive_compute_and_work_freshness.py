"""Regression tests for Batch 5 arch: archived worker compute, work_freshness and lazy version archive."""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.services.workbench.facts.production_capture import ProductionFactsCapture, resolve_active_scope
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_candidate_adoption_support import INTENT, preview
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute as compute_candidate
from tests.workbench.run_jobs_support import job_case as _job_case  # noqa: F401


def _op_ref(conn, op_id: int) -> str:
    return conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
    ).fetchone()[0]


def test_worker_saves_candidates_after_non_work_mutations(candidate_case):
    """T5-1: 受理后改批次备注、报工只补备注、改设备名，worker 仍只读受理归档并照常保存候选。"""
    case = candidate_case
    _, refs = compute_candidate(case)
    adopted = adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), "arch-base-v1-0001", INTENT)
    version = adopted["data"]["official_plan"]["version"]
    created = case.command(
        "create",
        case.task(version, case.op_id),
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T09:00:00",
            "completed_quantity": 3,
            "effective_processing_hours": 1.0,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
            "remark": "",
        },
    )
    report = created["data"]["rows"][0]
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()

    accepted = case.accept(key="arch-non-work-mutations", settings=case.settings("B1", "B2"))

    # 受理后发生非工作语义变更：改批次备注、给报工补备注、改设备展示名。
    case.conn.execute("UPDATE Batches SET remark='仅展示备注变更' WHERE batch_id='B2'")
    case.conn.execute("UPDATE Machines SET name='重命名车床' WHERE machine_id='M1'")
    case.conn.commit()
    case.command(
        "supplement",
        report["report_ref"],
        {
            "original_revision_ref": report["revision_ref"],
            "reason": "补充说明",
            "remark": "交班备注补充",
        },
    )

    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert result["state"] == "complete", result
    assert result["candidates"], result
    persisted = case.conn.execute(
        "SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (accepted["run_ref"],)
    ).fetchone()[0]
    assert persisted == "complete"


@pytest.mark.parametrize("mode", ["thread", "process"])
def test_worker_compute_reads_no_business_db_in_thread_and_process_modes(job_case, mode, monkeypatch):
    """T5-1: worker 计算期间（线程与子进程两种模式）只读受理归档，不读业务库、不写 snapshot.db。"""
    from core.services.workbench.run import worker as worker_module
    from web.bootstrap import run_compute_process

    case = job_case
    # 建一版正式计划并再添一批新单，确保归档计算走完基线底盘、资源、日历与台账全链路。
    publish_official_plan(
        case.conn,
        1,
        [{
            "op_id": case.op_id,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_time": "2026-09-09T08:00:00",
            "end_time": "2026-09-09T08:45:00",
        }],
    )
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()

    accepted = case.accept(key=f"arch-zero-db-{mode}", settings=case.settings("B1", "B2"))

    compute_queries = []
    if mode == "thread":
        original_compute = worker_module.compute_archived_run

        def traced_compute(row, decision_baseline):
            case.conn.set_trace_callback(compute_queries.append)
            try:
                return original_compute(row, decision_baseline)
            finally:
                case.conn.set_trace_callback(None)

        monkeypatch.setattr(worker_module, "compute_archived_run", traced_compute)
        runner = None
    else:
        original_runner = run_compute_process.run_compute_in_process

        def traced_runner(row, decision_baseline):
            assert isinstance(row, dict) and isinstance(decision_baseline, dict)
            case.conn.set_trace_callback(compute_queries.append)
            try:
                return original_runner(row, decision_baseline)
            finally:
                case.conn.set_trace_callback(None)

        runner = traced_runner

    result = WorkbenchRunWorker(case.conn, clock=datetime.now, compute_runner=runner).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert result["state"] == "complete", result
    assert result["candidates"], result
    assert compute_queries == [], compute_queries


def test_work_freshness_constants_scope_and_disposition_semantics(job_case):
    """T5-2: work_freshness 唯一常量、same_work_scope 与 disposition_semantics 契约。"""
    from core.services.workbench.batch.pinning import WorkbenchBatchPinService
    from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
    from core.services.workbench.facts.work_freshness import (
        BATCH_WORK_FIELDS,
        DELIVERY_BATCH_WORK_FIELDS,
        OP_WORK_FIELDS,
        batch_work_fields,
        delivery_batch_work_fields,
        disposition_semantics,
        execution_semantics,
        same_work_fields,
        same_work_scope,
    )
    from core.services.workbench.trial import work_scope

    assert "pinned" in BATCH_WORK_FIELDS
    assert "due_date" not in DELIVERY_BATCH_WORK_FIELDS and "pinned" not in DELIVERY_BATCH_WORK_FIELDS
    assert "op_code" not in OP_WORK_FIELDS and "op_type_name" not in OP_WORK_FIELDS
    assert "ready_date" in batch_work_fields(ready_check=True)
    assert "ready_date" not in batch_work_fields(ready_check=False)
    assert "ready_date" in delivery_batch_work_fields(ready_check=True)
    assert "ready_status" not in DELIVERY_BATCH_WORK_FIELDS
    assert "ready_status" not in delivery_batch_work_fields(ready_check=True)
    assert "ready_date" not in delivery_batch_work_fields(ready_check=False)
    assert "ready_status" not in delivery_batch_work_fields(ready_check=False)
    assert work_scope.batch_work_fields is batch_work_fields
    assert work_scope.OP_WORK_FIELDS is OP_WORK_FIELDS
    assert work_scope.delivery_batch_work_fields is delivery_batch_work_fields
    assert work_scope.same_work_fields is same_work_fields

    case = job_case
    # 先形成正式底盘，使公开钉死命令与运行归档均在真实底盘上执行。
    publish_official_plan(case.conn, 1, [{
        "op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
        "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T08:45:00",
    }])
    case.conn.commit()
    accepted = case.accept(key="arch-freshness-01")
    row = case.conn.execute(
        "SELECT conditions_archive_json, dispositions_json FROM WorkbenchRunJobs WHERE run_ref=?",
        (accepted["run_ref"],),
    ).fetchone()
    archive = json.loads(row["conditions_archive_json"])
    dispositions = json.loads(row["dispositions_json"])
    archived_capture = ArchivedFactsCapture(archive)
    batch_refs = [case.ref("batch", "B1")]
    op_ref = _op_ref(case.conn, case.op_id)
    assigned = [("machine", "M1"), ("operator", "O1")]

    def live_capture():
        cap = ProductionFactsCapture(case.conn)
        cap.bind_scope(resolve_active_scope(case.conn, batch_refs=batch_refs))
        return cap

    assert same_work_scope(
        archived_capture, live_capture(), batch_refs=batch_refs, assigned_resources=assigned, ready_check=True,
    )

    # 非工作字段变更（批次备注、设备展示名、工序编号/工种名）不破坏 same_work_scope。
    case.conn.execute("UPDATE Batches SET remark='备注变化' WHERE batch_id='B1'")
    case.conn.execute("UPDATE Machines SET name='改名车床' WHERE machine_id='M1'")
    case.conn.execute("UPDATE BatchOperations SET op_code='B1-RENAMED', op_type_name='改名工种' WHERE id=?", (case.op_id,))
    case.conn.commit()
    assert same_work_scope(
        archived_capture, live_capture(), batch_refs=batch_refs, assigned_resources=assigned, ready_check=True,
    )

    # 仅改 Batches.ready_date：ready_check=True 判定工作变化，ready_check=False 仅作展示不触发误拒。
    orig_ready_date = case.conn.execute("SELECT ready_date FROM Batches WHERE batch_id='B1'").fetchone()[0]
    case.conn.execute("UPDATE Batches SET ready_date='2026-09-12' WHERE batch_id='B1'")
    case.conn.commit()
    assert not same_work_scope(
        archived_capture, live_capture(), batch_refs=batch_refs, assigned_resources=assigned, ready_check=True,
    )
    assert same_work_scope(
        archived_capture, live_capture(), batch_refs=batch_refs, assigned_resources=assigned, ready_check=False,
    )
    case.conn.execute("UPDATE Batches SET ready_date=? WHERE batch_id='B1'", (orig_ready_date,))
    case.conn.commit()

    # 公开钉死命令改变 pinned 破坏 same_work_scope，解钉后恢复。
    pin_svc = WorkbenchBatchPinService(case.conn)
    assert pin_svc.set_pin(
        batch_refs[0], {"pinned": True}, request_key="arch-fresh-pin-0001"
    )["result"] == "committed"
    assert not same_work_scope(
        archived_capture, live_capture(), batch_refs=batch_refs, assigned_resources=assigned, ready_check=True,
    )
    assert pin_svc.set_pin(
        batch_refs[0], {"pinned": False}, request_key="arch-fresh-unpin-0001"
    )["result"] == "committed"
    assert same_work_scope(
        archived_capture, live_capture(), batch_refs=batch_refs, assigned_resources=assigned, ready_check=True,
    )

    # 工序工时变化破坏 same_work_scope。
    case.conn.execute("UPDATE BatchOperations SET unit_hours=0.75 WHERE id=?", (case.op_id,))
    case.conn.commit()
    assert not same_work_scope(
        archived_capture, live_capture(), batch_refs=batch_refs, assigned_resources=assigned, ready_check=True,
    )
    case.conn.execute("UPDATE BatchOperations SET unit_hours=0.25 WHERE id=?", (case.op_id,))
    case.conn.commit()

    # 同号删建设备（永久身份改变）破坏 same_work_scope。
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','待重建车床')")
    case.conn.commit()
    accepted_m2 = case.accept(key="arch-freshness-02")
    archive_m2 = json.loads(
        case.conn.execute("SELECT conditions_archive_json FROM WorkbenchRunJobs WHERE run_ref=?", (accepted_m2["run_ref"],)).fetchone()[0]
    )
    archived_m2 = ArchivedFactsCapture(archive_m2)
    assert same_work_scope(
        archived_m2, live_capture(), batch_refs=batch_refs,
        assigned_resources=[("machine", "M2"), ("operator", "O1")],
        ready_check=True,
    )
    case.conn.execute("DELETE FROM Machines WHERE machine_id='M2'")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','重建车床')")
    case.conn.commit()
    assert not same_work_scope(
        archived_m2, live_capture(), batch_refs=batch_refs,
        assigned_resources=[("machine", "M2"), ("operator", "O1")],
        ready_check=True,
    )

    # 全部走真实公开命令流程核验 execution_semantics / disposition_semantics（对象态与归档字典态一致）：
    # ① 真实报工 → 只改备注 → 改实际区间；② 设 ETA → 暂停（原子清 ETA）→ 取消暂停 → 再暂停（新 pause_ref）。
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.facts.run_input_codec import restore_execution_projection

    settings = case.settings("B1", start_date="2026-09-09")

    def preflight_dispositions(eval_at: datetime):
        prepared = PreflightService(case.conn).evaluate_input(
            settings, material_day="2026-09-09", evaluated_at=eval_at
        )
        projs = prepared.execution_projections.by_ref
        obj_rows = [{**item, "execution": projs[item["operation_ref"]]} for item in prepared.evaluation_rows]
        dict_rows = [{**item, "execution": projs[item["operation_ref"]].to_dict()} for item in prepared.evaluation_rows]
        assert disposition_semantics(obj_rows) == disposition_semantics(dict_rows)
        proj_obj = projs[op_ref]
        proj_dict = proj_obj.to_dict()
        assert execution_semantics(proj_obj) == execution_semantics(proj_dict)
        assert execution_semantics(restore_execution_projection(proj_dict)) == execution_semantics(proj_obj)
        return proj_obj, disposition_semantics(obj_rows)

    _base_proj, base_sem = preflight_dispositions(datetime(2026, 9, 9, 10, 0, 0))
    assert base_sem == disposition_semantics(dispositions)

    # ① 真实报工 → 只补备注（语义不变）→ 改实际结束区间（语义改变）。
    created = case.command(
        "create",
        case.task(1, case.op_id),
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T09:00:00",
            "completed_quantity": 1,
            "effective_processing_hours": 1.0,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
            "remark": "初版备注",
        },
    )
    assert created["result"] == "committed", created
    report = created["data"]["rows"][0]
    _r1_proj, r1_sem = preflight_dispositions(datetime(2026, 9, 9, 10, 0, 0))
    assert r1_sem != base_sem

    remark_only = case.command(
        "correct",
        report["report_ref"],
        {
            "original_revision_ref": report["revision_ref"],
            "reason": "补充说明",
            "remark": "更正后的备注",
        },
    )
    assert remark_only["result"] == "committed", remark_only
    supp_row = remark_only["data"]["rows"][0]
    assert supp_row["revision_ref"] != report["revision_ref"]
    _r2_proj, r2_sem = preflight_dispositions(datetime(2026, 9, 9, 10, 0, 0))
    assert r2_sem == r1_sem

    corrected = case.command(
        "correct",
        report["report_ref"],
        {
            "original_revision_ref": supp_row["revision_ref"],
            "reason": "核对结束时间",
            "actual_end": "2026-09-09T09:30:00",
            "effective_processing_hours": 1.5,
        },
    )
    assert corrected["result"] == "committed", corrected
    _r3_proj, r3_sem = preflight_dispositions(datetime(2026, 9, 9, 10, 0, 0))
    assert r3_sem != r1_sem

    # ② 设 ETA → 暂停（原子移除 ETA）→ 取消暂停 → 再暂停（产生新的 pause_ref，语义不同）。
    progress_clock = [datetime(2026, 9, 9, 10, 0, 0)]
    progress = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: progress_clock[0], actor_provider=lambda: "班长甲"
    )
    eta_res = progress.set_finish_estimate(
        op_ref,
        {"estimated_finish_at": "2026-09-09T14:00:00", "declared_operator": "操作员甲"},
        request_key="arch-fresh-eta-0001",
    )
    assert eta_res["result"] == "committed", eta_res
    eta_proj, eta_sem = preflight_dispositions(datetime(2026, 9, 9, 10, 0, 0))
    assert eta_proj.finish_estimate == "2026-09-09T14:00:00"
    assert eta_sem != r3_sem

    progress_clock[0] = datetime(2026, 9, 9, 10, 5, 0)
    p1_res = progress.register_pause(
        op_ref,
        {"reason": "让急单", "declared_operator": "操作员甲"},
        request_key="arch-fresh-pause-0001",
    )
    assert p1_res["result"] == "committed", p1_res
    p1_proj, p1_sem = preflight_dispositions(datetime(2026, 9, 9, 10, 5, 0))
    assert p1_proj.finish_estimate is None and p1_proj.open_pause is not None
    assert p1_proj.open_pause.pause_ref == p1_res["data"]["pause_ref"]
    assert p1_sem != eta_sem and p1_sem != r3_sem

    progress_clock[0] = datetime(2026, 9, 9, 10, 10, 0)
    cancel_res = progress.cancel_pause(
        op_ref,
        {"pause_ref": p1_res["data"]["pause_ref"]},
        request_key="arch-fresh-cancel-0001",
    )
    assert cancel_res["result"] == "committed", cancel_res
    cancel_proj, cancel_sem = preflight_dispositions(datetime(2026, 9, 9, 10, 10, 0))
    assert cancel_proj.open_pause is None and cancel_proj.finish_estimate is None
    assert cancel_sem != p1_sem and cancel_sem == r3_sem

    progress_clock[0] = datetime(2026, 9, 9, 10, 15, 0)
    p2_res = progress.register_pause(
        op_ref,
        {"reason": "换刀再暂停", "declared_operator": "操作员甲"},
        request_key="arch-fresh-pause-0002",
    )
    assert p2_res["result"] == "committed", p2_res
    p2_proj, p2_sem = preflight_dispositions(datetime(2026, 9, 9, 10, 15, 0))
    assert p2_proj.open_pause is not None
    assert p2_proj.open_pause.pause_ref != p1_proj.open_pause.pause_ref
    assert execution_semantics(p2_proj) != execution_semantics(p1_proj)
    assert p2_sem != p1_sem and p2_sem != cancel_sem


def test_material_freshness_follows_operation_readiness_semantics(candidate_case):
    """同源物料新鲜度：按 operation_readiness / disposition_semantics 判定，不因存储自增行号或不影响齐套结果的冗余到货编辑误拒；
    真影响齐套结果（待复核、推迟到齐日、缺料、需求超量）准确拒绝 candidate_disposition_mismatch。"""
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import material_row_key, normalize_material_changes
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.batch.facts import BatchFacts, BatchFactScope
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService

    case = candidate_case
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    b1_ref = case.ref("batch", "B1")
    op_ref = _op_ref(case.conn, case.op_id)
    material_ref = case.ref("material", "STEEL")

    def save_material_changes(payload):
        with TransactionManager(case.conn).transaction():
            scope = BatchFactScope(
                BatchFacts(case.conn, material_day="2026-09-09"),
                command=True,
                mode="single_instance",
                target_ref=b1_ref,
            )
            outcome = WorkbenchBatchMaterialService(case.conn).apply_normalized(
                scope, b1_ref, normalize_material_changes(payload)
            )
            return outcome

    def current_req_id() -> int:
        return case.conn.execute("SELECT id FROM BatchMaterials WHERE batch_id='B1'").fetchone()[0]

    def current_arrival_ids():
        return [
            row[0]
            for row in case.conn.execute("SELECT id FROM BatchMaterialArrivals ORDER BY id").fetchall()
        ]

    # 准备一条绑定工序、含两条同日同量到货的齐套物料需求（available=3, required=6，两条 09-07/3 件）。
    base_arrivals = [
        {"arrival_date": "2026-09-07", "quantity": 3},
        {"arrival_date": "2026-09-07", "quantity": 3},
    ]
    save_material_changes({
        "removed_keys": [],
        "rows": [{
            "row_key": None,
            "material_ref": material_ref,
            "required_quantity": 6,
            "available_quantity": 3,
            "operation_ref": op_ref,
            "arrivals": base_arrivals,
        }],
    })
    orig_req_id = current_req_id()
    orig_arrival_ids = current_arrival_ids()

    def run_candidate(key: str) -> str:
        accepted = case.accept(
            key=key, settings=case.settings("B1", start_date="2026-09-09", material_strategy="stage")
        )
        run_res = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
            accepted["run_ref"], admit_claim=nullcontext(True)
        )
        assert run_res is not None and run_res["state"] == "complete" and run_res["candidates"], run_res
        return run_res["candidates"][0]["candidate_ref"]

    # 场景 1：公开改量 3 -> 4 -> 3 产生真实待复核标志（quantity_review_required=1）：
    # 预览返回阻断 candidate_disposition_mismatch，旧票采用报 409 candidate_disposition_mismatch；
    # 公开 materials_update 复核并重建到货后重签采用通过。
    from core.services.workbench.batch.service import WorkbenchBatchService

    def update_batch_quantity(quantity: int):
        with TransactionManager(case.conn).transaction():
            scope = BatchFactScope(
                BatchFacts(case.conn, material_day="2026-09-09"),
                command=True,
                mode="single_instance",
                target_ref=b1_ref,
            )
            batch_svc = WorkbenchBatchService(case.conn)
            batch_svc.apply_prepared(batch_svc.preparation(scope).prepare("update", {"fields": {"quantity": quantity}}, b1_ref))

    cand_1 = run_candidate("mat-fresh-run-01")
    row_key_1 = material_row_key(b1_ref, orig_req_id)
    token_1_review = preview(case, cand_1)
    update_batch_quantity(4)
    update_batch_quantity(3)
    assert case.conn.execute(
        "SELECT reviewed_batch_quantity, quantity_review_required FROM BatchMaterials WHERE id=?",
        (orig_req_id,),
    ).fetchone()[:] == (None, 1)
    review_prev = adoption_service(case.conn).preview(cand_1)
    assert review_prev["validation"]["can_adopt"] is False
    assert review_prev["validation"]["issues"][0]["code"] == "candidate_constraint_unproven"
    with pytest.raises(WorkbenchCommandRejected) as review_adopt_exc:
        adoption_service(case.conn).adopt(cand_1, token_1_review, "mat-fresh-review-stale-01", INTENT)
    assert review_adopt_exc.value.status == 409 and review_adopt_exc.value.code == "candidate_constraint_unproven"

    # 公开 materials_update 复核并把到货 09-07/3 件改为 09-08 再改回 09-07（物理到货 ID 递增），重签采用通过。
    save_material_changes({
        "removed_keys": [],
        "rows": [{
            "row_key": row_key_1,
            "material_ref": material_ref,
            "required_quantity": 6,
            "available_quantity": 3,
            "operation_ref": op_ref,
            "arrivals": [
                {"arrival_date": "2026-09-08", "quantity": 3},
                {"arrival_date": "2026-09-07", "quantity": 3},
            ],
        }],
    })
    save_material_changes({
        "removed_keys": [],
        "rows": [{
            "row_key": row_key_1,
            "material_ref": material_ref,
            "required_quantity": 6,
            "available_quantity": 3,
            "operation_ref": op_ref,
            "arrivals": base_arrivals,
        }],
    })
    assert current_arrival_ids() != orig_arrival_ids
    token_1 = preview(case, cand_1)
    adopted_1 = adoption_service(case.conn).adopt(cand_1, token_1, "mat-fresh-arrival-roundtrip-01", INTENT)
    assert adopted_1["result"] == "committed", adopted_1

    # 场景 2：删除需求后重建同等语义需求，或做不影响齐套可用下界的冗余到货拆分/删减，预览均放行；
    # 随后逐项改变真实齐套语义（推迟到齐日、到货不足缺料、需求量超可用）均准确拦在 candidate_disposition_mismatch；
    # 恢复同等齐套语义后持票采用成功。
    cand_2 = run_candidate("mat-fresh-run-02")
    req_before_rebuild = current_req_id()
    save_material_changes({"removed_keys": [material_row_key(b1_ref, req_before_rebuild)], "rows": []})
    save_material_changes({
        "removed_keys": [],
        "rows": [{
            "row_key": None,
            "material_ref": material_ref,
            "required_quantity": 6,
            "available_quantity": 3,
            "operation_ref": op_ref,
            "arrivals": base_arrivals,
        }],
    })
    rebuilt_req_id = current_req_id()
    assert rebuilt_req_id != req_before_rebuild
    rebuilt_key = material_row_key(b1_ref, rebuilt_req_id)

    # 冗余到货条数由 2 条减为 1 条（available=3 + 09-07/3 = 6，到齐日仍为 09-07）不触发误拒。
    save_material_changes({
        "removed_keys": [],
        "rows": [{
            "row_key": rebuilt_key,
            "material_ref": material_ref,
            "required_quantity": 6,
            "available_quantity": 3,
            "operation_ref": op_ref,
            "arrivals": [{"arrival_date": "2026-09-07", "quantity": 3}],
        }],
    })
    token_2 = preview(case, cand_2)

    def assert_blocked(expected_code: str):
        blocked = adoption_service(case.conn).preview(cand_2)
        assert blocked["validation"]["can_adopt"] is False
        assert blocked["validation"]["issues"][0]["code"] == expected_code
        with pytest.raises(WorkbenchCommandRejected) as adopt_exc:
            adoption_service(case.conn).adopt(cand_2, token_2, f"mat-mismatch-{current_arrival_ids()}", INTENT)
        assert adopt_exc.value.status == 409 and adopt_exc.value.code == expected_code

    for expected_code, mutation in (
        # 到齐日期由 09-07 推迟至 09-08（真实改变 material_ready_date -> disposition 不一致）。
        ("candidate_disposition_mismatch", {"arrivals": [{"arrival_date": "2026-09-08", "quantity": 3}]}),
        # 到货不足导致整批无可用可排工序（available=3 + 2 < 6，状态转为 material_not_ready）。
        ("candidate_constraint_unproven", {"arrivals": [{"arrival_date": "2026-09-07", "quantity": 2}]}),
        # 需求数量超出现有+到货导致整批缺料。
        ("candidate_constraint_unproven", {"required_quantity": 10, "arrivals": [{"arrival_date": "2026-09-07", "quantity": 3}]}),
    ):
        row_payload = {
            "row_key": rebuilt_key,
            "material_ref": material_ref,
            "required_quantity": 6,
            "available_quantity": 3,
            "operation_ref": op_ref,
            "arrivals": base_arrivals,
            **mutation,
        }
        save_material_changes({"removed_keys": [], "rows": [row_payload]})
        assert_blocked(expected_code)

    # 恢复同等齐套语义后，候选预览与持票采用通过。
    save_material_changes({
        "removed_keys": [],
        "rows": [{
            "row_key": rebuilt_key,
            "material_ref": material_ref,
            "required_quantity": 6,
            "available_quantity": 3,
            "operation_ref": op_ref,
            "arrivals": base_arrivals,
        }],
    })
    fresh_token = preview(case, cand_2)
    adopted_2 = adoption_service(case.conn).adopt(cand_2, fresh_token, "mat-fresh-rebuilt-adopt-01", INTENT)
    assert adopted_2["result"] == "committed", adopted_2


def test_preflight_for_selected_batch_does_not_load_deferred_rows(candidate_case, monkeypatch):
    """T6-5: version_archive 惰性化——只勾 B1 的预检不加载 ScheduleDeferredOperations 待料宽行。"""
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts, BatchFactScope
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService

    case = candidate_case
    # v1 正式计划安排 B1，并让 B3 按阶段待料写入 ScheduleDeferredOperations。
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.batch("B3")
    b3_op = case.operation("B3")
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        b3_ref = case.ref("batch", "B3")
        b3_op_ref = _op_ref(case.conn, b3_op)
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=b3_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b3_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [{
                "row_key": None,
                "material_ref": case.ref("material", "STEEL"),
                "required_quantity": 3,
                "available_quantity": 0,
                "operation_ref": b3_op_ref,
                "arrivals": [],
            }],
        }))
    _, refs = compute_candidate(case, settings=case.settings("B1", "B3", material_strategy="stage"))
    adopted = adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), "arch-lazy-v1-0001", INTENT)
    version = adopted["data"]["official_plan"]["version"]
    assert case.conn.execute(
        "SELECT COUNT(*) FROM ScheduleDeferredOperations WHERE version=? AND batch_id='B3'", (version,)
    ).fetchone()[0] == 1

    captured_tables = []
    original_capture = WorkbenchPreflightFactsRepository.capture_table

    def track_capture(self, name):
        captured_tables.append(name)
        return original_capture(self, name)

    monkeypatch.setattr(WorkbenchPreflightFactsRepository, "capture_table", track_capture)
    result = PreflightService(case.conn).evaluate_input(
        case.settings("B1"), material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    )
    assert result.data["counts"]["blocked_tasks"] == 0
    assert "ScheduleDeferredOperations" not in captured_tables


def test_execution_fact_adaptation_uses_live_operation_hours_not_version_row_hours(candidate_case):
    """T6-5: 工艺改工时后，执行事实适配取调用方读源 BatchOperations 的现场工时，而非版本排程行旧工时。"""
    from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
    from core.services.scheduler.run.schedule_execution_resource_facts import collect_resource_execution_facts

    case = candidate_case
    # v1 发布时 B1-1 是非零工时（unit_hours=0.25），Schedule 行冻结为非零工时。
    _, refs = compute_candidate(case)
    adopted = adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), "arch-live-hours-v1", INTENT)
    version = adopted["data"]["official_plan"]["version"]
    # 登记一条零时长点报工（起止同刻，有效工时 0）。
    created = case.command(
        "create",
        case.task(version, case.op_id),
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T08:00:00",
            "completed_quantity": 3,
            "effective_processing_hours": 0,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    op_ref = created["data"]["rows"][0]["operation_ref"]

    # 工艺将现场 BatchOperations 改为零工时（setup_hours=0, unit_hours=0），但 Schedule 版本行仍是 0.25。
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=0 WHERE id=?", (case.op_id,))
    case.conn.commit()
    assert case.conn.execute("SELECT unit_hours FROM Schedule WHERE version=? AND op_id=?", (version, case.op_id)).fetchone()[0] == 0.25

    capture = ProductionFactsCapture(case.conn)
    capture.bind_scope(resolve_active_scope(case.conn, batch_refs=[case.ref("batch", "B1")]))
    with ledger_read_snapshot(case.conn) as ledger_scope:
        projections = ledger_scope.reader.project_operation_map(ledger_scope, [op_ref])
        facts, _ = collect_resource_execution_facts(
            prev_version=version,
            execution_projections=projections,
            capture=capture,
            ledger=ledger_scope,
            evaluated_at=datetime(2026, 9, 10, 12),
        )
    # 若误用版本行旧工时 0.25，零时长报工会被判 execution_ledger_actual_interval_missing；用现场零工时则合法通过。
    assert facts[case.op_id].execution_protection_reasons == ()
