"""Batch 6 T7 回归：试调草稿实时算账单、方案保存同事务落 WorkbenchPlanImpacts、历史读账单与资源指标按需构造。"""

from __future__ import annotations

import pytest

from core.models.enums import PlanImpactColorTier, PlanImpactReferenceKind, PlanImpactTargetKind
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_decision_history import admit_history_query
from core.models.workbench_trial_codec import load_object
from core.services.workbench.facts.decision_read_models import build_resource_metrics_from_summaries
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.history.metrics import project_history_metrics
from core.services.workbench.history.queries import read_decision_history
from core.services.workbench.history.reading import HistoryReader
from core.services.workbench.history_entries.catalog import read_history_entries_page
from core.services.workbench.run.decision_resource_engine import ResourceWindowInput, ResourceWindowMetrics
from core.services.workbench.trial.delivery import current_delivery
from data.repositories.workbench_plan_impacts_repo import WorkbenchPlanImpactsRepository
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository
from tests.workbench.trial_adoption_support import INTENT
from tests.workbench.trial_adoption_support import service as adoption_service
from tests.workbench.trial_support import (
    batch_command,
    candidate,
    changed,
    create,
    official,
    read_draft,
    read_scenario,
    service,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401


def test_trial_draft_and_save_produce_plan_impacts_and_drop_comparison_batches(trial_case):
    """T7 测试 1：草稿把按期批次改晚到超期，草稿投影 impacts 记红、impact_summary.red=1；保存落账单且快照排除 batches/impacts。"""
    case = trial_case
    # B1 交期 2026-09-09（次日零点 09-10 00:00 起超期）；原安排 09-09 08:00-11:00 按期。
    batch_command(case, "B1", due_date="2026-09-09")
    base = official(case)
    plan_ref = base["base"]["plan_ref"]
    draft = create(case, base, key="impact-draft-create-01")

    assert "batches" not in draft["comparison"]
    assert draft["impact_summary"] == {"red": 0, "orange": 0, "yellow": 0, "green": 1, "neutral": 0}
    initial_row, = draft["impacts"]
    assert initial_row["batch_id"] == "B1"
    assert initial_row["color_tier"] == PlanImpactColorTier.GREEN.value
    assert initial_row["shift_hours"] == 0.0
    assert initial_row["op_changes_state"] == "complete" and initial_row["machine_change_count"] == 0
    assert initial_row["before"]["planned_finish"] == "2026-09-09T11:00:00"
    assert initial_row["after"]["planned_finish"] == "2026-09-09T11:00:00"

    # 把 B1 改晚到 2026-09-10 08:00-11:00（跨过 09-10 00:00 交期截止 -> 超期 11 小时 -> red，同时改派 M2/O2 记换设备）。
    updated = changed(
        case,
        draft,
        start="2026-09-10T08:00:00",
        machine="M2",
        operator="O2",
        key="impact-draft-change-01",
    )
    assert "batches" not in updated["comparison"]
    assert updated["impact_summary"] == {"red": 1, "orange": 0, "yellow": 0, "green": 0, "neutral": 0}
    moved_row, = updated["impacts"]
    assert moved_row["batch_id"] == "B1"
    assert moved_row["color_tier"] == PlanImpactColorTier.RED.value
    assert moved_row["shift_hours"] == 24.0
    assert moved_row["slack_hours"] == -11.0
    assert moved_row["machine_change_count"] == 1
    assert moved_row["op_total"] == 1 and moved_row["op_changed"] == 1
    assert moved_row["after"]["is_overdue"] is True
    assert moved_row["after"]["delay_hours"] == 11.0
    assert updated["comparison"]["late_count"] == 1
    assert updated["comparison"]["total_delay_hours"] == 11.0

    # 保存方案：同事务落 WorkbenchPlanImpacts，目标=('trial_scenario', S)，对照=('official_plan', plan_ref)。
    saved = written_scenario(service(case.conn), service(case.conn).save(
        updated["draft_ref"],
        {"name": "延后超期方案"},
        updated["write_context"]["write_token"],
        "impact-draft-save-01",
    ))
    assert "batches" not in saved["comparison"]
    assert saved["impact_summary"] == {"red": 1, "orange": 0, "yellow": 0, "green": 0, "neutral": 0}
    assert saved["impacts"] == updated["impacts"]

    # 核查物理账单表与编码快照排除。
    persisted = WorkbenchPlanImpactsRepository(case.conn).list_impacts(
        target_kind=PlanImpactTargetKind.TRIAL_SCENARIO.value,
        target_ref=saved["scenario_ref"],
        reference_kind=PlanImpactReferenceKind.OFFICIAL_PLAN.value,
        reference_ref=plan_ref,
    )
    assert len(persisted) == 1
    assert persisted[0]["color_tier"] == PlanImpactColorTier.RED.value
    assert persisted[0]["machine_change_count"] == 1
    assert persisted[0]["details"]["before"]["planned_finish"] == "2026-09-09T11:00:00"
    assert persisted[0]["details"]["after"]["planned_finish"] == "2026-09-10T11:00:00"

    stored_header = WorkbenchTrialRepository(case.conn).scenario_header_without_resources(saved["scenario_ref"])
    assert stored_header is not None
    raw_snapshot = load_object(stored_header["snapshot_json"])["snapshot"]
    assert {"impacts", "impact_summary", "comparison", "time_scope"}.isdisjoint(raw_snapshot)


def test_trial_save_rollback_leaves_no_orphan_scenario_or_impacts(trial_case, monkeypatch):
    """普通保存写账单阶段失败时整事务回滚，方案表、方案行表、账单表均无残留。"""
    case = trial_case
    draft = create(case, official(case), key="impact-rollback-create-01")

    def boom(self, rows):
        raise RuntimeError("模拟账单写入失败")

    monkeypatch.setattr(WorkbenchPlanImpactsRepository, "insert_many", boom)
    with pytest.raises(WorkbenchCommandRejected) as caught:
        service(case.conn).save(
            draft["draft_ref"],
            {"name": "应当回滚的方案"},
            draft["write_context"]["write_token"],
            "impact-rollback-save-01",
        )
    assert caught.value.code == "storage_failure"
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchTrialScenarios").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchTrialScenarioRows").fetchone()[0] == 0
    assert case.conn.execute(
        "SELECT COUNT(*) FROM WorkbenchPlanImpacts WHERE target_kind=?",
        (PlanImpactTargetKind.TRIAL_SCENARIO.value,),
    ).fetchone()[0] == 0


def test_trial_multi_scenario_impacts_are_independent_and_candidate_reference(trial_case):
    """T7 测试 4：候选来源同一草稿先后保存两份方案，两份账单各自独立，对照均为 ('run_candidate', C)。"""
    case = trial_case
    batch_command(case, "B1", due_date="2026-09-09")
    base = candidate(case)
    cand_ref = base["base"]["candidate_ref"]
    draft = create(case, base, key="impact-multi-create-01")

    # 方案甲：保持原安排 -> green。
    first = written_scenario(service(case.conn), service(case.conn).save(
        draft["draft_ref"],
        {"name": "方案甲-按期"},
        draft["write_context"]["write_token"],
        "impact-multi-save-01",
    ))
    assert first["impact_summary"]["green"] == 1

    # 草稿继续改晚到超期 -> 保存方案乙 -> red。
    reread = read_draft(case.conn, draft["draft_ref"])
    moved_draft = changed(
        case,
        reread,
        start="2026-09-10T08:00:00",
        machine="M2",
        operator="O2",
        key="impact-multi-change-01",
    )
    second = service(case.conn).save(
        moved_draft["draft_ref"],
        {"name": "方案乙-超期"},
        moved_draft["write_context"]["write_token"],
        "impact-multi-save-02",
    )["data"]

    repo = WorkbenchPlanImpactsRepository(case.conn)
    rows_first = repo.list_impacts(
        target_kind=PlanImpactTargetKind.TRIAL_SCENARIO.value,
        target_ref=first["scenario_ref"],
        reference_kind=PlanImpactReferenceKind.RUN_CANDIDATE.value,
        reference_ref=cand_ref,
    )
    rows_second = repo.list_impacts(
        target_kind=PlanImpactTargetKind.TRIAL_SCENARIO.value,
        target_ref=second["scenario_ref"],
        reference_kind=PlanImpactReferenceKind.RUN_CANDIDATE.value,
        reference_ref=cand_ref,
    )
    assert len(rows_first) == 1 and rows_first[0]["color_tier"] == PlanImpactColorTier.GREEN.value
    assert len(rows_second) == 1 and rows_second[0]["color_tier"] == PlanImpactColorTier.RED.value

    reopened_first = read_scenario(case.conn, first["scenario_ref"])
    reopened_second = read_scenario(case.conn, second["scenario_ref"])
    assert reopened_first["impact_summary"] == {"red": 0, "orange": 0, "yellow": 0, "green": 1, "neutral": 0}
    assert reopened_second["impact_summary"] == {"red": 1, "orange": 0, "yellow": 0, "green": 0, "neutral": 0}
    assert reopened_first["comparison"]["late_count"] == 0
    assert reopened_second["comparison"]["late_count"] == 1


def test_trial_history_delivery_metrics_read_from_plan_impacts_and_paths_updated(trial_case):
    """T7 测试 3：历史延误批次、总延误从账单 after 读回，证据路径与 root_base 基线标签一致。"""
    case = trial_case
    batch_command(case, "B1", due_date="2026-09-09")
    base = official(case)
    plan_ref = base["base"]["plan_ref"]
    draft = create(case, base, key="impact-hist-create-01")
    updated = changed(
        case,
        draft,
        start="2026-09-10T08:00:00",
        machine="M2",
        operator="O2",
        key="impact-hist-change-01",
    )
    saved = service(case.conn).save(
        updated["draft_ref"],
        {"name": "历史账单验证方案"},
        updated["write_context"]["write_token"],
        "impact-hist-save-01",
    )["data"]
    adopter = adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True
    adopted = adopter.adopt(
        saved["scenario_ref"],
        checked["write_context"]["write_token"],
        "impact-hist-adopt-01",
        INTENT,
    )
    assert adopted["result"] == "committed", adopted

    data, _snapshot = read_decision_history(
        case.conn,
        {
            "timeline": "official",
            "metric_keys": (
                "overdue_count,total_tardiness_hours,changed_operation_count,"
                "machine_change_count,makespan_hours,machine_utilization_ratio,machine_balance_cv"
            ),
        },
        bind_snapshot=lambda _scope, state: state,
    )
    trial_entry = next(item for item in data["entries"] if item["source_kind"] == "trial_adoption")
    metrics = trial_entry["metrics"]
    assert metrics["overdue_count"]["value"] == 1
    assert metrics["overdue_count"]["source"]["path"] == "plan_impacts"
    assert metrics["total_tardiness_hours"]["value"] == 11.0
    assert metrics["total_tardiness_hours"]["source"]["path"] == "plan_impacts"
    assert metrics["changed_operation_count"]["value"] == 1
    assert metrics["changed_operation_count"]["source"]["path"] == "WorkbenchTrialScenarioRows"
    assert metrics["changed_operation_count"]["comparison_baseline"] == "plan:" + plan_ref
    assert metrics["machine_change_count"]["value"] == 1
    assert metrics["machine_change_count"]["source"]["path"] == "WorkbenchTrialScenarioRows"
    assert metrics["machine_change_count"]["comparison_baseline"] == "plan:" + plan_ref
    assert metrics["makespan_hours"]["source"]["path"] == "WorkbenchTrialScenarioRows.current_json"
    assert metrics["machine_utilization_ratio"]["numerator_hours"] is not None
    assert metrics["machine_utilization_ratio"]["denominator_hours"] is not None
    assert metrics["machine_balance_cv"]["numerator_hours"] is not None
    assert metrics["machine_balance_cv"]["denominator_hours"] is not None


def test_history_resource_metrics_build_only_requested_keys(trial_case):
    """T7 测试 5（R12 推迟项 5）：只请求单个资源指标时，生成器与引擎仅构造请求的键，不生成其他 23 个指标。"""
    case = trial_case
    draft = create(case, official(case), key="impact-res-create-01")
    saved = service(case.conn).save(
        draft["draft_ref"],
        {"name": "资源指标按需构造"},
        draft["write_context"]["write_token"],
        "impact-res-save-01",
    )["data"]
    adopter = adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert adopter.adopt(
        saved["scenario_ref"],
        checked["write_context"]["write_token"],
        "impact-res-adopt-01",
        INTENT,
    )["result"] == "committed"

    query, _ = admit_history_query({"timeline": "official", "metric_keys": "machine_utilization_ratio"}, strict_json=False)
    with candidate_read_snapshot(case.conn):
        entries = read_history_entries_page(case.conn, query, all_rows=True, decoded_by_ref={})
        trial_entry = next(item for item in entries if item["source_kind"] == "trial_adoption")
        reader = HistoryReader(case.conn, common_window=None)
        packet = reader.metric_packet(trial_entry)
        condition = reader.condition_source(packet)
        bounds = reader.window_bounds(packet, 7)

        from core.services.workbench.facts.trial_scenario_archive import saved_effective_members
        from core.services.workbench.trial.capacity import resource_sides
        from core.services.workbench.trial.constraints import build_archived_trial_intervals
        from core.services.workbench.trial.occupancy import closed_out_actuals

        active_rows, active_refs, _effective_refs = saved_effective_members(packet.saved, packet.rows, condition.origin)
        trial_intervals = build_archived_trial_intervals(
            packet.rows,
            condition.origin,
            execution={row["operation_ref"]: task["execution"] for task, row in zip(packet.saved["tasks"], packet.rows)},
            active_refs=active_refs, saved=packet.saved,
        )
        occupancy = resource_sides(trial_intervals, active_rows=active_rows, closed_out=closed_out_actuals(condition.origin))
        engine = ResourceWindowMetrics(
            ResourceWindowInput(
                bounds.start,
                bounds.end,
                condition.calendar,
                [{**item, "saved_id": condition.calendar.bindings.get((item["kind"], item["ref"]))} for item in occupancy.cohort],
                reference_available=True,
                side_tasks=lambda _key: occupancy.tasks,
                task_intervals=lambda _key: occupancy.intervals,
                actual_occupancy_refs=lambda _key: occupancy.actual_refs,
                computation_key=lambda key: key,
            )
        )
        only_util = engine.metrics(packet.ref, keys=frozenset(("machine_utilization_ratio",)))
        assert set(only_util) == {"machine_utilization_ratio"}
        assert only_util["machine_utilization_ratio"]["numerator_hours"] is not None
        assert only_util["machine_utilization_ratio"]["denominator_hours"] is not None

        only_cv = engine.metrics(packet.ref, keys=frozenset(("operator_balance_cv",)))
        assert set(only_cv) == {"operator_balance_cv"}

        # 直接核生成器同样只构造请求的键集合。
        summaries = {kind: engine.summary(packet.ref, kind) for kind in ("machine", "operator")}
        w_rows = {row["ref"]: engine.window_row(packet.ref, row["ref"]) for row in engine.resources}
        direct = build_resource_metrics_from_summaries(
            summaries, w_rows, engine.resources, True, keys=frozenset(("machine_occupied_hours",))
        )
        assert set(direct) == {"machine_occupied_hours"}

        # 确认 current_delivery 直接汇总有效交付行列表。
        reopened = read_scenario(case.conn, saved["scenario_ref"])
        after_rows = [row["after"] for row in reopened["impacts"] if row["after"] is not None]
        worked = current_delivery(after_rows)
        assert worked["late_count"] == 0 and worked["delivery_summary"]["batch_count"] == 1

        # 通过历史投影只请求 machine_utilization_ratio（不请求 balance_cv）不抛 KeyError。
        proj_util = project_history_metrics(reader, trial_entry, query)
        assert set(proj_util["metrics"]) == {"machine_utilization_ratio"}
        assert proj_util["metrics"]["machine_utilization_ratio"]["numerator_hours"] is not None


def test_trial_impact_op_total_includes_waiting_material_and_excludes_unarranged_closed_out(trial_case, monkeypatch):
    """A05：B1 含 1 道已安排 + 1 道有效待料工序时 op_total=2（与候选分母一致）；B2 未安排已结案工序不计入 op_total。"""
    from contextlib import nullcontext
    from datetime import date, datetime

    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from data.repositories.workbench_run_repo import WorkbenchRunRepository
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.trial_adoption_support import field_create, op_ref, sync_clocks

    case = trial_case
    # B1：seq=1（已安排）+ seq=2（缺料暂缓，有效未安排）；B2：seq=1（整批完工结案，未安排且 closed_out）。
    op_waiting = case.operation(batch="B1", seq=2, setup_hours=0, unit_hours=1)
    waiting_ref = op_ref(case.conn, op_waiting)
    case.batch("B2", due_date="2026-09-25")
    op_closed = case.operation(batch="B2", seq=1, setup_hours=0, unit_hours=1)
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": op_closed, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-08T08:00:00", "end_time": "2026-09-08T11:00:00"},
        ],
    )
    case.conn.commit()

    # 1. 通过真实报工接口将 B2 整批完工结案，并给 B1 seq=2 录入缺料需求。
    now = [datetime(2026, 9, 9, 9, 0)]
    _clock, field_api = sync_clocks(case, monkeypatch, now)
    done_res = field_create(
        field_api,
        case.task(1, op_closed),
        case.values(
            3,
            actual_start="2026-09-08T08:00:00",
            actual_end="2026-09-08T10:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    assert done_res["result"] == "committed"
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=b1_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            b1_ref,
            normalize_material_changes({
                "removed_keys": [],
                "rows": [{
                    "row_key": None,
                    "material_ref": case.ref("material", "STEEL"),
                    "required_quantity": 3,
                    "available_quantity": 0,
                    "operation_ref": waiting_ref,
                    "arrivals": [],
                }],
            }),
        )

    # 2. 运行真实排产（分期排料）：B1 为 1 排 + 1 有效待料（分母 2），B2 为未安排已结案（分母 0）。
    accepted = case.accept(
        settings=case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-12", material_strategy="stage")
    )
    run = WorkbenchRunWorker(case.conn, clock=lambda: now[0]).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] == "partial", run
    cand_ref = run["candidates"][0]["candidate_ref"]
    cand_totals = WorkbenchRunRepository(case.conn).active_operation_counts_by_batch(accepted["run_ref"], cand_ref)
    assert cand_totals[b1_ref] == 2
    assert cand_totals.get(b2_ref, 0) == 0

    # 3. 基于该候选建草稿、保存并核对 WorkbenchPlanImpacts，op_total 与候选分母完全一致。
    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="a05-op-total-create-01")
    assert len(draft["tasks"]) == 1
    assert [row["operation_ref"] for row in draft["unplanned_operations"]] == [waiting_ref]
    draft_by_batch = {row["batch_id"]: row for row in draft["impacts"]}
    assert draft_by_batch["B1"]["op_total"] == 2 and draft_by_batch["B1"]["op_changed"] == 0
    assert draft_by_batch["B2"]["op_total"] == 0

    saved = written_scenario(service(case.conn), service(case.conn).save(
        draft["draft_ref"],
        {"name": "A05 分母一致方案"},
        draft["write_context"]["write_token"],
        "a05-op-total-save-01",
    ))
    saved_by_batch = {row["batch_id"]: row for row in saved["impacts"]}
    assert saved_by_batch["B1"]["op_total"] == 2
    assert saved_by_batch["B2"]["op_total"] == 0
    persisted = {
        row["batch_id"]: row
        for row in WorkbenchPlanImpactsRepository(case.conn).list_impacts(
            target_kind=PlanImpactTargetKind.TRIAL_SCENARIO.value,
            target_ref=saved["scenario_ref"],
            reference_kind=PlanImpactReferenceKind.RUN_CANDIDATE.value,
            reference_ref=cand_ref,
        )
    }
    assert persisted["B1"]["details"]["op_total"] == 2
    assert persisted["B2"]["details"]["op_total"] == 0


def test_r2_a04_exited_batch_impact_has_none_after_and_pins_by_permanent_ref(trial_case):
    """R2-A04：已退出批次账单 after=None/neutral/unavailable；撤出前已钉住按永久 batch_ref 保持 True，同号重建新批不串号。"""
    from contextlib import nullcontext
    from datetime import datetime

    from core.services.workbench.batch.pinning import WorkbenchBatchPinService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.batch_support import delete_batch, withdraw_batch
    from tests.workbench.run_candidate_adoption_support import service as cand_adoption_service

    case = trial_case
    cadopt = cand_adoption_service(case.conn)

    def _run_adopt(tag):
        run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
            case.accept(key=f"r2-a04-run-{tag}", settings=case.settings("B1", "B2"))["run_ref"], admit_claim=nullcontext(True)
        )
        c = run["candidates"][0]["candidate_ref"]
        return cadopt.adopt(c, cadopt.preview(c)["write_context"]["write_token"], f"r2-a04-adopt-{tag}", INTENT)["data"]["official_plan"]

    case.batch("B2", due_date="2026-09-25")
    case.operation("B2", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1)
    case.conn.commit()
    v1 = _run_adopt("000001")
    pinner = WorkbenchBatchPinService(case.conn)
    assert pinner.set_pin(case.ref("batch", "B2"), {"pinned": True}, request_key="r2-a04-pin-old-0001")["result"] == "committed"
    withdraw_batch(case.conn, "B2")

    plan_base = {"base": {"plan_ref": v1["plan_ref"]}}
    b2 = next(row for row in create(case, plan_base, key="r2-a04-create-0001")["impacts"] if row["batch_id"] == "B2")
    assert b2["membership_state"] == "reference_only" and b2["after"] is None and b2["is_pinned"] is True
    assert b2["due_date"] == b2["before"]["due_date"] == "2026-09-25"
    assert b2["new_finish_at"] is None and b2["shift_hours"] is None
    assert b2["op_changes_state"] == "unavailable" and b2["machine_change_count"] is None
    assert b2["color_tier"] == PlanImpactColorTier.NEUTRAL.value

    assert pinner.set_pin(case.ref("batch", "B2"), {"pinned": False}, request_key="r2-a04-unpin-old-01")["result"] == "committed"
    delete_batch(case.conn, "B2")
    case.batch("B2", due_date="2026-09-28")
    case.operation("B2", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1)
    case.conn.commit()
    _run_adopt("000002")
    assert pinner.set_pin(case.ref("batch", "B2"), {"pinned": True}, request_key="r2-a04-pin-new-0001")["result"] == "committed"
    b2_old = next(row for row in create(case, plan_base, key="r2-a04-create-0002")["impacts"] if row["batch_id"] == "B2")
    assert b2_old["membership_state"] == "reference_only" and b2_old["after"] is None and b2_old["is_pinned"] is False
    assert b2_old["op_changes_state"] == "unavailable" and b2_old["machine_change_count"] is None
