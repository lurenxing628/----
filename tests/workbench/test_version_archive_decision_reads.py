"""铁律①：候选与决策对比的正式侧只读基线版本自有的归档。

排产受理时的正式计划 v1 只按它自己的 ``Schedule`` 行、``ScheduleVersionBatches`` 批次头与
``ScheduleDeferredOperations`` 待料工序回看：v1 里未开工的批次此后被删除、同批号重建或改了交期，正式侧照样
展示 v1 发布时的那一批（发布时的交期与永久编号），双侧甘特、交付、决策准备与工作区都不再去现场或本次归档的
活表里找它；候选侧仍读本次受理归档里的批次与工序。本次受理的批次在交付对比的两侧共用受理时的批次头。
"""

from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_baseline import RunCandidateBaselineScope
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.candidate_read_source import read_candidate_source
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_baseline import read_decision_baseline
from core.services.workbench.run.candidate_baseline import WorkbenchRunCandidateBaselineQueryService
from core.services.workbench.run.candidate_comparison import read_candidate_comparison
from core.services.workbench.run.decision import load_run_decision
from core.services.workbench.run.decision_preparation_queries import (
    load_preparation_details,
    normalize_preparation_filters,
)
from core.services.workbench.run.decision_queries import load_decision_details, normalize_filters
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.decision_workspace import load_reference_workspace
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import delete_batch, withdraw_batch
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import FIRST_READ, read_view

PUBLISHED_DUE = "2026-09-25"
NOOP_BIND = lambda scope, state: state  # noqa: E731


def _run(case, key, *batches, state="complete", **settings):
    accepted = case.accept(key="version-archive-decision-" + key, settings=case.settings(*batches, **settings))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == state, run
    return read_candidate_source(CandidateStore(case.conn), run["candidates"][0]["candidate_ref"])


def _adopt(case, key, source):
    ref = source.candidate["candidate_ref"]
    adopter = service(case.conn)
    checked = adopter.preview(ref)
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(ref, checked["write_context"]["write_token"], "version-archive-decision-adopt-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]


def _publish_v1(case):
    """v1 排了 B1（未开工）与 B2，两批交期都是 ``PUBLISHED_DUE``。"""
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    return _adopt(case, "v1", _run(case, "v1", "B1", "B2"))


def _delete_b1(case):
    """B1 在已发布的 v1 里：先经公开撤出命令撤出，再经公开批量删除删掉，两条命令各自开事务并提交。"""
    withdraw_batch(case.conn, "B1")
    delete_batch(case.conn, "B1")


def _operation_ref(case, op_id):
    return case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=?", (str(op_id),)
    ).fetchone()[0]


def _official_reads(case, source):
    """候选与决策对比读取正式侧的各个入口，全部只读本次运行的受理归档与保存的读模型。"""
    run_ref, cand_ref = source.run["run_ref"], source.candidate["candidate_ref"]
    official = admit_decision_query(selected_candidate_ref=cand_ref, comparison_mode="admission_official")
    baseline = read_decision_baseline(source.capture, source.facts, source.disposition)
    comparison, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(
        RunCandidateBaselineScope(cand_ref), bind_snapshot=NOOP_BIND, continuation=False)
    full = admit_decision_query(selected_candidate_ref=cand_ref, comparison_mode="admission_official",
                                resource_view="full_candidate")
    workspace, _ = read_view(load_reference_workspace, case.conn, run_ref, bind_snapshot=NOOP_BIND, admitted_query=full)
    decision, _ = read_view(load_run_decision, case.conn, run_ref, bind_snapshot=NOOP_BIND, admitted_query=official)
    operations, _ = read_view(load_decision_details, case.conn, run_ref, "operations", bind_snapshot=NOOP_BIND,
                                          filters=normalize_filters("operations"), admitted_query=official)
    batches, _ = read_view(load_decision_details, case.conn, run_ref, "batches", bind_snapshot=NOOP_BIND,
                                       filters=normalize_filters("batches"), admitted_query=official)
    preparation, _ = read_view(load_preparation_details, case.conn, run_ref, bind_snapshot=NOOP_BIND,
                                              filters=normalize_preparation_filters("preparation"),
                                              admitted_query=official)
    dashboard, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(
        cand_ref, "2026-09-09T00:00:00", "2026-09-26T00:00:00"), **FIRST_READ)
    return {"baseline": baseline, "comparison": comparison, "workspace": workspace, "decision": decision,
            "operations": operations, "batches": batches, "preparation": preparation, "dashboard": dashboard}


def test_official_side_keeps_published_batch_after_it_is_deleted_rebuilt_and_redated(candidate_case):
    case = candidate_case
    v1 = _publish_v1(case)
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")
    b1_op_ref = _operation_ref(case, case.op_id)
    # v1 之后：未开工的 B1 从当前正式版撤出后整批删除，再用同一批号重建（新的永久编号、新交期与新工序）；B2 改了交期。
    _delete_b1(case)
    case.batch("B1", due_date="2026-10-30")
    case.operation("B1")
    case.conn.execute("UPDATE Batches SET due_date='2026-10-10' WHERE batch_id='B2'")
    case.conn.commit()
    rebuilt_ref = case.ref("batch", "B1")
    assert rebuilt_ref != b1_ref
    source = _run(case, "b2-only", "B2")
    assert source.facts.baseline["version"] == v1["version"]

    reads = _official_reads(case, source)

    # 决策正式基线：v1 的 B1 仍按发布时的批次头展示，已删的工序没有受理时的执行记录。
    tasks = {row["operation_ref"]: row for row in reads["baseline"]["tasks"]}
    gone = tasks[b1_op_ref]
    assert (gone["batch_ref"], gone["batch_label"], gone["due_date"]) == (b1_ref, "B1", PUBLISHED_DUE)
    assert gone["execution_at_generation"] is None and gone["retention_reason"] == "none"
    assert {row["batch_ref"] for row in tasks.values()} == {b1_ref, b2_ref}

    # 候选对照：B1 的工序只在正式计划里，仍可按 v1 的批次筛选。
    rows = {row["operation_ref"]: row for row in reads["comparison"]["comparisons"]}
    assert rows[b1_op_ref]["status"] == "baseline_only"
    assert (rows[b1_op_ref]["batch_ref"], rows[b1_op_ref]["due_date"]) == (b1_ref, PUBLISHED_DUE)
    only_b1, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(
        RunCandidateBaselineScope(source.candidate["candidate_ref"], batch_ref=b1_ref), bind_snapshot=NOOP_BIND, continuation=False)
    assert [row["operation_ref"] for row in only_b1["comparisons"]] == [b1_op_ref]

    # 正式侧工作区（方案全部安排）：交付按 v1 批次头与 v1 范围，双侧甘特按 v1 冻结的工艺关系；重建的 B1 不混入。
    workspace = reads["workspace"]
    assert {row["operation_ref"] for row in workspace["tasks"]} == set(tasks)
    assert set(workspace["workspace_scope"]["batch_refs"]) == {b1_ref, b2_ref}
    deliveries = {row["batch_ref"]: row for row in workspace["delivery_risks"]["items"]}
    assert set(deliveries) == {b1_ref, b2_ref}
    assert (deliveries[b1_ref]["due_date"], deliveries[b1_ref]["operation_count"],
            deliveries[b1_ref]["schedule_complete"]) == (PUBLISHED_DUE, 1, True)
    # 受理批次两侧共用受理时批次头：B2 发布后改的交期在正式侧交付也按受理时的值计。
    assert deliveries[b2_ref]["due_date"] == "2026-10-10"
    graph = workspace["gantt_graph"]
    assert graph["state"] == "available"
    assert {node["operation_ref"] for node in graph["nodes"]} == set(tasks)

    # 受理批次 B2 的交付对比：两侧用同一把交期尺子（受理时的交期），差值只反映排程变化。
    batches = {row["batch_ref"]: row for row in reads["dashboard"]["batches"]}
    assert set(batches) == {b2_ref}
    assert (batches[b2_ref]["before"]["due_date"], batches[b2_ref]["after"]["due_date"]) == ("2026-10-10", "2026-10-10")
    assert reads["decision"]["baseline"]["coverage"]["delivery"]["batch_count"] == 1
    decision_batches = {row["batch_ref"]: row for row in reads["batches"]["items"]}
    assert decision_batches[b2_ref]["before"]["due_date"] == "2026-10-10"
    assert decision_batches[b2_ref]["after"]["due_date"] == "2026-10-10"
    # 决策明细只列本次受理的工序；正式侧读 v1 归档，B1 已删不影响它们。
    assert {row["batch_ref"] for row in reads["operations"]["items"]} == {b2_ref}
    assert {row["operation_ref"] for row in reads["preparation"]["items"]} == {
        row["operation_ref"] for row in reads["operations"]["items"]}
    # 已删后同号重建的 B1，其旧永久身份 b1_ref 在持久影响账单中记 is_pinned=0。
    from core.models.enums import PlanImpactReferenceKind, PlanImpactTargetKind
    from data.repositories.workbench_plan_impacts_repo import WorkbenchPlanImpactsRepository

    old_b1_impact = WorkbenchPlanImpactsRepository(case.conn).get_impact(
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
        target_ref=source.candidate["candidate_ref"],
        reference_kind=PlanImpactReferenceKind.OFFICIAL_PLAN.value,
        reference_ref=v1["plan_ref"],
        batch_ref=b1_ref,
    )
    assert old_b1_impact["details"]["membership_state"] == "reference_only"
    assert old_b1_impact["is_pinned"] == 0


def test_official_side_reads_are_unchanged_by_deleting_a_published_batch_after_admission(candidate_case):
    case = candidate_case
    _publish_v1(case)
    b1_op_ref = _operation_ref(case, case.op_id)
    source = _run(case, "b2-before-delete", "B2")
    before = _official_reads(case, source)
    assert b1_op_ref in {row["operation_ref"] for row in before["baseline"]["tasks"]}
    _delete_b1(case)
    after = _official_reads(case, read_candidate_source(CandidateStore(case.conn), source.candidate["candidate_ref"]))
    assert after == before


def test_official_side_of_a_deleted_batch_keeps_its_published_quantities(candidate_case):
    """删除 v1 里未开工的 B1、只受理 B2：本次没有 B1 的执行资料，正式侧 B1 的目标量与批次数量直接读 v1 排程行冻结的值，
    只记“排产时执行资料缺失”这一项缺口。"""
    case = candidate_case
    _publish_v1(case)
    b1_op_ref = _operation_ref(case, case.op_id)
    frozen = tuple(case.conn.execute(
        "SELECT quantity, batch_quantity FROM Schedule WHERE version=1 AND operation_ref=?", (b1_op_ref,)).fetchone())
    _delete_b1(case)
    source = _run(case, "b2-after-delete-quantity", "B2")
    assert b1_op_ref not in source.facts.execution

    reads = _official_reads(case, source)
    sides = [next(row for row in rows if row["operation_ref"] == b1_op_ref) for rows in (
        reads["baseline"]["tasks"], reads["comparison"]["comparisons"], reads["workspace"]["tasks"])]
    for row in sides:
        assert (row["quantity"], row["batch_quantity"]) == frozen
        assert [gap["field"] for gap in row["data_gaps"]] == ["execution_at_generation"]
        assert row["execution_at_generation"] is None


def _reference_workspace(case, source, view, batch_ref=None):
    query = admit_decision_query(selected_candidate_ref=source.candidate["candidate_ref"],
                                 comparison_mode="admission_official", resource_view=view)
    return read_view(load_reference_workspace, case.conn, source.run["run_ref"], bind_snapshot=NOOP_BIND, admitted_query=query,
                                    batch_ref=batch_ref)[0]


def _wait_for_material(case, op_id):
    """``op_id`` 所在批次登记一笔尚未到料的物料需求：分阶段排产把它留作待料工序。"""
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    operation_ref = _operation_ref(case, op_id)
    batch_id = case.conn.execute("SELECT batch_id FROM BatchOperations WHERE id=?", (op_id,)).fetchone()[0]
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", batch_id)
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"),
                                          "required_quantity": 3, "available_quantity": 0,
                                          "operation_ref": operation_ref, "arrivals": []}]}))


def test_full_reference_workspace_shows_the_whole_published_version_with_its_deferred_batch(candidate_case):
    """v1 排了 B1、把 B3 整批留作待料；本次只受理 B1。正式参考工作区的“方案全部安排”按 v1 自己的归档展示整版：
    批次含 v1 的全部批次头，待料工序读 v1 归档的标签、延后原因与工时标准；“本次所选批次”与原安排对照仍只看本次
    受理的批次，对照里原版整批待料、本次没选的批次没有工序可比。"""
    case = candidate_case
    case.batch("B3", quantity=4)
    waiting = case.operation("B3", setup_us=HOUR_US // 2, unit_us=HOUR_US // 4)
    case.conn.commit()
    _wait_for_material(case, waiting)
    _adopt(case, "deferred-v1", _run(case, "deferred-v1", "B1", "B3", state="partial", material_strategy="stage"))
    b1_ref, b3_ref, b3_op_ref = case.ref("batch", "B1"), case.ref("batch", "B3"), _operation_ref(case, waiting)
    from tests.workbench.batch_support import withdraw_batch

    withdraw_batch(case.conn, "B3")
    # v1 之后 B3 改了交期：正式侧仍按 v1 的批次头展示。
    case.conn.execute("UPDATE Batches SET due_date='2026-10-30' WHERE batch_id='B3'")
    case.conn.commit()
    source = _run(case, "b1-only", "B1", start_date="2026-09-11")
    cand_ref = source.candidate["candidate_ref"]

    def workspace(view, batch_ref=None):
        return _reference_workspace(case, source, view, batch_ref)

    full = workspace("full_candidate")
    assert full["workspace_scope"]["batch_refs"] == sorted({b1_ref, b3_ref})
    assert b3_op_ref in full["workspace_scope"]["operation_refs"]
    assert b3_ref in {row["batch_ref"] for row in full["delivery_risks"]["items"]}
    deferred = {row["operation_ref"]: row for row in full["unplanned_operations"]}[b3_op_ref]
    assert (deferred["status"], deferred["reason"]) == (
        "skipped", {"code": "material_deferred", "message": "原正式来源因物料未齐套，将这道工序保留为待料暂缓。"})
    assert (deferred["batch_ref"], deferred["batch_label"], deferred["due_date"], deferred["quantity"],
            deferred["batch_quantity"]) == (b3_ref, "B3", PUBLISHED_DUE, 4, 4)
    assert (deferred["process_label"], deferred["process_type_ref"]) == ("Turning", case.ref("op_type", "T1"))
    effort = deferred["operation_effort"]
    assert (effort["allocation_state"], effort["source"]) == ("deferred", "internal")
    standard = effort["standard"]
    assert (standard["setup_standard_hours"], standard["unit_standard_hours"], standard["target_quantity"],
            standard["remaining_quantity"], standard["standard_total_hours"]) == (0.5, 0.25, 4, None, 1.5)

    # 钻取原版整批待料的批次：没有排程行，只有它的待料工序。
    drilled = workspace("full_candidate", b3_ref)
    assert drilled["tasks"] == []
    assert [row["operation_ref"] for row in drilled["unplanned_operations"]] == [b3_op_ref]

    # “本次所选批次”只看本次受理的 B1。
    selected = workspace("selected_batches")
    assert selected["workspace_scope"]["batch_refs"] == [b1_ref]
    assert b3_op_ref not in {row["operation_ref"] for row in selected["unplanned_operations"]}
    with pytest.raises(WorkbenchCommandRejected) as outside:
        workspace("selected_batches", b3_ref)
    assert (outside.value.code, outside.value.status) == ("entity_not_found", 404)

    # 原安排对照按 v1 批次头认得 B3，它整批待料、本次没选，没有两侧都无时段的对照行。
    only_b3, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(
        RunCandidateBaselineScope(cand_ref, batch_ref=b3_ref), bind_snapshot=NOOP_BIND, continuation=False)
    assert (only_b3["comparisons"], only_b3["operation_count"], only_b3["batch_ref"]) == ([], 0, b3_ref)


def test_reference_workspace_reads_an_admitted_operation_the_version_deferred_from_its_archive(candidate_case):
    """v1 把 B1 的第 2 道工序留作待料；本次受理 B1 时它已可排。两种视图里正式侧都按 v1 归档展示这道待料工序
    （发布时的批次头交期、延后原因与工时标准），候选侧才读本次受理的资料。"""
    case = candidate_case
    second = case.operation(seq=2, setup_us=HOUR_US // 2, unit_us=HOUR_US // 4)
    case.conn.commit()
    _wait_for_material(case, second)
    _adopt(case, "stage-v1", _run(case, "stage-v1", "B1", state="partial", material_strategy="stage"))
    second_ref = _operation_ref(case, second)
    case.conn.execute("UPDATE Batches SET due_date='2026-10-30' WHERE batch_id='B1'")
    case.conn.commit()
    source = _run(case, "strict-current", "B1", ready_check=False, material_strategy="strict")
    assert source.disposition[second_ref]["status"] == "eligible"
    for view in ("selected_batches", "full_candidate"):
        row = {item["operation_ref"]: item for item in _reference_workspace(case, source, view)["unplanned_operations"]}[
            second_ref]
        assert (row["status"], row["reason"]["code"], row["due_date"]) == ("skipped", "material_deferred", PUBLISHED_DUE)
        assert row["operation_effort"]["allocation_state"] == "deferred"
        assert row["operation_effort"]["standard"]["standard_total_hours"] == 1.25


def test_http_workspaces_preserve_standard_evidence_source_tristate(candidate_case):
    """M-05：紧凑缓存工作区（候选与正式参考）完整保留 standard.evidence_source 三态（缺键 / 显式 None / 非空字典）。"""
    from core.models.workbench_run_effort import public_operation_effort
    from core.services.workbench.run.workspace_rows import WorkspaceRowInterner
    from tests.workbench.run_candidate_support import BASE, api

    # 1. 驻留器三态隔离：缺键与显式 None 不得合流。
    interner = WorkspaceRowInterner()
    base_std = {
        "basis": "frozen_standard",
        "setup_standard_hours": 0.5,
        "unit_standard_hours": 0.25,
        "target_quantity": 4,
        "remaining_quantity": None,
        "standard_total_hours": 1.5,
        "state": "available",
        "reason": None,
    }
    s_absent = interner.intern_standard(base_std)
    s_none = interner.intern_standard({**base_std, "evidence_source": None})
    s_dict = interner.intern_standard({**base_std, "evidence_source": {"kind": "official_plan", "version": 1}})
    assert s_absent is not s_none and s_none is not s_dict
    assert "evidence_source" not in s_absent.to_dict()
    assert "evidence_source" in s_none.to_dict() and s_none.to_dict()["evidence_source"] is None
    assert s_dict.to_dict()["evidence_source"] == {"kind": "official_plan", "version": 1}

    # 2. 真实 HTTP 终态候选与正式参考工作区：待料行外层 evidence_source=None 而 standard.evidence_source 非空，
    #    未覆盖工序 standard 缺 evidence_source 键，且与非缓存基线 operation_effort 逐键一致。
    case = candidate_case
    second = case.operation(seq=2, setup_us=HOUR_US // 2, unit_us=HOUR_US // 4)
    case.conn.commit()
    _wait_for_material(case, second)
    v1_source = _run(case, "m05-v1", "B1", state="partial", material_strategy="stage")
    v1 = _adopt(case, "m05-v1", v1_source)
    case.batch("B2")
    uncovered = case.operation("B2")
    case.conn.commit()
    first_ref = _operation_ref(case, case.op_id)
    second_ref = _operation_ref(case, second)
    uncovered_ref = _operation_ref(case, uncovered)
    source = _run(case, "m05-v2", "B1", "B2", state="partial", material_strategy="stage")
    run_ref, cand_ref = source.run["run_ref"], source.candidate["candidate_ref"]

    expected_ref = _reference_workspace(case, source, "full_candidate")
    expected_cand_efforts = {
        op_ref: public_operation_effort(raw) for op_ref, raw in source.operation_effort_projection.items()
    }

    client = api(case)
    cand_resp = client.get(f"{BASE}/candidates/{cand_ref}/workspace")
    assert cand_resp.status_code == 200, cand_resp.get_json()
    cand_data = cand_resp.get_json()["data"]
    cand_rows = {row["operation_ref"]: row for row in cand_data["tasks"] + cand_data["unplanned_operations"]}
    assert set(cand_rows) == {first_ref, second_ref, uncovered_ref}
    for op_ref, row in cand_rows.items():
        assert row["operation_effort"] == expected_cand_efforts[op_ref]
        assert row["operation_effort"]["standard"]["evidence_source"] == {"kind": "admission", "run_ref": run_ref}

    ref_resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/reference-workspace",
        query_string={
            "selected_candidate_ref": cand_ref,
            "comparison_mode": "admission_official",
            "resource_view": "full_candidate",
        },
    )
    assert ref_resp.status_code == 200, ref_resp.get_json()
    ref_data = ref_resp.get_json()["data"]
    expected_ref_rows = {
        row["operation_ref"]: row for row in expected_ref["tasks"] + expected_ref["unplanned_operations"]
    }
    actual_ref_rows = {row["operation_ref"]: row for row in ref_data["tasks"] + ref_data["unplanned_operations"]}
    assert set(actual_ref_rows) == {first_ref, second_ref, uncovered_ref}
    for op_ref, row in actual_ref_rows.items():
        assert row["operation_effort"] == expected_ref_rows[op_ref]["operation_effort"]

    deferred_effort = actual_ref_rows[second_ref]["operation_effort"]
    assert deferred_effort["allocation_state"] == "deferred"
    assert deferred_effort["evidence_source"] is None
    assert "evidence_source" in deferred_effort["standard"]
    std_ev = deferred_effort["standard"]["evidence_source"]
    assert isinstance(std_ev, dict)
    assert std_ev["plan_ref"] == v1["plan_ref"] and std_ev["version"] == v1["version"]
    assert std_ev["run_ref"] == v1_source.run["run_ref"] and std_ev["candidate_ref"] == v1_source.candidate["candidate_ref"]
    uncovered_std = actual_ref_rows[uncovered_ref]["operation_effort"]["standard"]
    assert "evidence_source" not in uncovered_std
    assert uncovered_std["reason"]["code"] == "standard_effort_missing"
