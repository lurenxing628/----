"""Batch 6 T7 回归：试调草稿实时算账单、方案保存同事务落 WorkbenchPlanImpacts、历史读账单与资源指标按需构造。"""

from __future__ import annotations

from datetime import datetime

import pytest

from core.models.duration import HOUR_US
from core.models.enums import PlanImpactColorTier, PlanImpactReferenceKind, PlanImpactTargetKind
from core.models.workbench_decision_history import admit_history_query
from core.models.workbench_trial_codec import load_object
from core.services.workbench.batch.pinning import WorkbenchBatchPinService
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.decision_read_models import build_resource_metrics_from_summaries
from core.services.workbench.facts.delivery_projection import delivery_summary
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.history.metrics import materialize_history_metrics, project_history_metrics
from core.services.workbench.history.queries import read_decision_history
from core.services.workbench.history.reading import HistoryReader
from core.services.workbench.history_entries.catalog import read_history_entries_page
from core.services.workbench.run.decision_resource_engine import ResourceWindowInput, ResourceWindowMetrics
from core.services.workbench.trial.delivery import current_delivery
from data.repositories.workbench_plan_impacts_repo import WorkbenchPlanImpactsRepository
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository
from tests._support.gantt_current_js import run_current_js
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.plan_read_support import make_api
from tests.workbench.run_candidate_adoption_support import adopt_public
from tests.workbench.run_jobs_support import run_public
from tests.workbench.trial_adoption_support import INTENT, external_operation, op_ref, save_and_adopt_service
from tests.workbench.trial_adoption_support import service as adoption_service
from tests.workbench.trial_support import (
    NOW,
    batch_command,
    candidate,
    changed,
    create,
    move,
    official,
    read_draft,
    read_scenario,
    report_internal,
    save_scenario,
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
    def _without_diag_basis(rows):
        out = []
        for row in rows:
            item = dict(row)
            for side_key in ("before", "after"):
                side = item[side_key]
                if side is not None and side.get("delay_diagnosis") is not None:
                    diag = {k: v for k, v in side["delay_diagnosis"].items() if k not in ("basis", "check_targets")}
                    diag["confirmed_items"] = [
                        {
                            **entry,
                            "references": [r for r in entry["references"] if r["label"] not in ("任务编号", "安排编号")],
                        }
                        for entry in diag["confirmed_items"]
                    ]
                    item[side_key] = {**side, "delay_diagnosis": diag}
            out.append(item)
        return out

    assert _without_diag_basis(saved["impacts"]) == _without_diag_basis(updated["impacts"])
    assert updated["impacts"][0]["after"]["delay_diagnosis"]["basis"] == "trial_live"
    assert saved["impacts"][0]["after"]["delay_diagnosis"]["basis"] == "trial_saved"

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
    assert metrics["changed_operation_count"]["source"]["path"] == "plan_impacts"
    assert metrics["changed_operation_count"]["comparison_baseline"] == "plan:" + plan_ref
    assert metrics["machine_change_count"]["value"] == 1
    assert metrics["machine_change_count"]["source"]["path"] == "plan_impacts"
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
        cohort = [{**item, "saved_id": condition.calendar.bindings.get((item["kind"], item["ref"]))} for item in occupancy.cohort]
        materialize_history_metrics(reader, trial_entry, query)

    # 读快照关闭后才投影：资源窗口引擎与历史投影都要调内核。
    engine = ResourceWindowMetrics(
        ResourceWindowInput(
            bounds.start,
            bounds.end,
            lambda: condition.calendar,
            cohort,
            reference_available=True,
            side_tasks=lambda _key: occupancy.tasks,
            task_intervals=lambda _key: occupancy.intervals,
            actual_occupancy_refs=lambda _key: occupancy.actual_refs,
            computation_key=lambda key: key,
            budget=reader.occupancy_budget,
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

    # 通过历史投影只请求 machine_utilization_ratio（不请求 balance_cv）不抛 KeyError。
    proj_util = project_history_metrics(reader, trial_entry, query)
    assert set(proj_util["metrics"]) == {"machine_utilization_ratio"}
    assert proj_util["metrics"]["machine_utilization_ratio"]["numerator_hours"] is not None

    # 确认 current_delivery 读有效交付行列表的汇总（交期汇总是内核调用，放在读快照之外）。
    reopened = read_scenario(case.conn, saved["scenario_ref"])
    after_rows = [row["after"] for row in reopened["impacts"] if row["after"] is not None]
    worked = current_delivery(delivery_summary(after_rows))
    assert worked["late_count"] == 0 and worked["delivery_summary"]["batch_count"] == 1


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
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.trial_adoption_support import field_create, op_ref, sync_clocks

    case = trial_case
    # B1：seq=1（已安排）+ seq=2（缺料暂缓，有效未安排）；B2：seq=1（整批完工结案，未安排且 closed_out）。
    op_waiting = case.operation(batch="B1", seq=2, setup_us=0, unit_us=HOUR_US)
    waiting_ref = op_ref(case.conn, op_waiting)
    case.batch("B2", due_date="2026-09-25")
    op_closed = case.operation(batch="B2", seq=1, setup_us=0, unit_us=HOUR_US)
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
    run = WorkbenchRunWorker(case.conn, clock=lambda: now[0], solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] == "partial", run
    cand_ref = run["candidates"][0]["candidate_ref"]
    # 候选自比账单的 op_total 就是该候选各批的有效工序数（分母）。
    cand_totals = {
        row["batch_ref"]: row["details"]["op_total"]
        for row in WorkbenchPlanImpactsRepository(case.conn).list_impacts(
            target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
            target_ref=cand_ref,
            reference_kind=PlanImpactReferenceKind.RUN_CANDIDATE.value,
            reference_ref=cand_ref,
        )
    }
    assert cand_totals[b1_ref] == 2
    assert cand_totals[b2_ref] == 0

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

    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.batch_support import delete_batch, withdraw_batch
    from tests.workbench.run_candidate_adoption_support import service as cand_adoption_service

    case = trial_case
    cadopt = cand_adoption_service(case.conn)

    def _run_adopt(tag):
        run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
            case.accept(key=f"r2-a04-run-{tag}", settings=case.settings("B1", "B2"))["run_ref"], admit_claim=nullcontext(True)
        )
        c = run["candidates"][0]["candidate_ref"]
        return cadopt.adopt(c, cadopt.preview(c)["write_context"]["write_token"], f"r2-a04-adopt-{tag}", INTENT)["data"]["official_plan"]

    case.batch("B2", due_date="2026-09-25")
    case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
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
    case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _run_adopt("000002")
    assert pinner.set_pin(case.ref("batch", "B2"), {"pinned": True}, request_key="r2-a04-pin-new-0001")["result"] == "committed"
    b2_old = next(row for row in create(case, plan_base, key="r2-a04-create-0002")["impacts"] if row["batch_id"] == "B2")
    assert b2_old["membership_state"] == "reference_only" and b2_old["after"] is None and b2_old["is_pinned"] is False
    assert b2_old["op_changes_state"] == "unavailable" and b2_old["machine_change_count"] is None


# ---------------------------------------------------------------------------
# 方案 1A：试调含实绩变化与换设备的统一口径（TrialOperationChange）在七处读面逐位一致。
# ---------------------------------------------------------------------------

_CHANGE_SURFACES_PROGRAM = r"""
const TrialResults = h.module('TrialResults.jsx').default, TrialExport = h.module('TrialExport.js').default;
const TrialGantt = h.module('TrialGantt.jsx').default;
h.runtime.history = {state: null};
const view = value => h.setStub('TrialViewState.js', {useView: () => ({value: {mode: 'machine', baseline: false,
  only_changed: false, query: '', result_tab: 'tasks', ...value}, change: () => true, reset() {}})});
const rows = output => output.text.trim().split('\r\n').map(row => row.split(',').map(cell => cell.replace(/^﻿/, '').replace(/^"|"$/g, '')));
return sourceData.map(data => {
  view({});
  const list = h.walk(h.render(TrialResults.Results, {data, onSelect() {}}))
    .find(node => node.type === 'table' && node.props['aria-label'] === '全部工序安排');
  const header = h.walk(list).filter(node => node.type === 'th').map(h.text);
  const cells = Object.fromEntries(h.walk(list).find(node => node.type === 'tbody').children
    .map(row => [h.text(row.children[header.indexOf('批次 / 工序')]), h.text(row.children[header.indexOf('变更')])]));
  view({only_changed: true});
  const shown = [...new Set(h.walk(h.render(TrialGantt, {data, selected: null, onSelect() {}, detailsOpen: false, onToggleDetails() {}}))
    .filter(node => node.type === 'div' && node.props['data-trial-task'] !== undefined).map(node => node.props['data-trial-task']))].sort();
  const csv = rows(TrialExport.csv(data)), column = name => csv[0].indexOf(name);
  const exported = Object.fromEntries(csv.slice(1).map(row => [row[column('批次')], [row[column('调整工序数')], row[column('换设备工序数')]]]));
  return {cells, shown, exported};
});
"""

_CHANGE_KIND_TEXT = {"trial_edit": "试调改动", "execution_change": "实绩变化", "unchanged": "未变"}


def _task_changes(data):
    """Each task's change by ``batch_id · process_label sequence`` (the tasks table's own row label)."""
    return {
        task["batch_id"] + " · " + task["process_label"] + " " + str(task["sequence"]):
            (task["changed"], task["change_kind"], task["machine_change_pending"])
        for task in data["tasks"]
    }


def _batch_counts(data):
    return {row["batch_id"]: (row["op_changed"], row["machine_change_count"]) for row in data["impacts"]}


def _assert_change_surfaces(readings, *, tasks, batches):
    """Every reading (a draft view, its saved scenario reopened) shows the same changes: its tasks
    (``changed / change_kind / machine_change_pending``), its batch impacts and the comparison totals they sum to, and
    the page itself rendering them: the tasks table's 变更 cell, the Gantt's 仅变更 filter and the comparison CSV's two
    count columns."""
    changed_total = sum(changed for changed, _moved in batches.values())
    moved_total = sum(moved for _changed, moved in batches.values())
    for data in readings:
        assert _task_changes(data) == tasks
        assert _batch_counts(data) == batches
        assert (data["comparison"]["changed_operations"], data["comparison"]["moved_operations"]) == (changed_total, moved_total)
    shown = run_current_js(_CHANGE_SURFACES_PROGRAM, readings)["result"]
    assert len(shown) == len(readings) > 0
    for data, page in zip(readings, shown):
        assert page["cells"] == {
            label: _CHANGE_KIND_TEXT[kind] + ("换设备待核" if pending else "") for label, (_c, kind, pending) in tasks.items()
        }
        assert page["shown"] == sorted(task["task_ref"] for task in data["tasks"] if task["changed"])
        assert page["exported"] == {batch: [str(changed), str(moved)] for batch, (changed, moved) in batches.items()}
    return changed_total, moved_total


def _history_change_counts(case):
    """The adopted trial's two change counts as the official history reads them, asked for alone: the read snapshot
    must already hold the saved bill when it seals (``materialize_history_metrics``)."""
    data, _snapshot = read_decision_history(
        case.conn, {"timeline": "official", "metric_keys": "changed_operation_count,machine_change_count"},
        bind_snapshot=lambda _scope, state: state,
    )
    metrics = next(item for item in data["entries"] if item["source_kind"] == "trial_adoption")["metrics"]
    assert {metrics[key]["source"]["path"] for key in ("changed_operation_count", "machine_change_count")} == {"plan_impacts"}
    return metrics["changed_operation_count"]["value"], metrics["machine_change_count"]["value"]


def _adopt(case, scenario_ref, key):
    """Adopt the saved scenario through the public preview and adoption; returns the new official version."""
    adopter = adoption_service(case.conn)
    checked = adopter.preview(scenario_ref)
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(scenario_ref, checked["write_context"]["write_token"], key, INTENT)
    assert adopted["result"] == "committed", adopted
    return adopted["data"]["official_plan"]["version"]


def test_trial_changes_with_floor_actuals_count_once_on_every_surface(trial_case):
    """方案 1A 五类场景放进同一份正式计划（每批一个工作日，第 1 道 08–11、其余批次的第 2 道 13–16 不报工让批次不结案），
    建稿后只动 ①② 两批的安排，③④⑤ 由现场报工带来：草稿顶部汇总、批次账单、任务表、页面「变更」一格、甘特「仅变更」、
    对比导出与保存后重开逐位相同。

    ① B1 手工改派 M1→M2：试调改动，计 1 道、换设备 1。
    ② B2 前道推后并顺延同机后道：两道都是试调改动，计 2 道、换设备 0。
    ③ B3 现场在 M2 做完；B4 现场 M1→M2→M1 三段做完：都是实绩变化，各计换设备 1（回返只算一次换设备）。
    ④ B5 现场按原计划时段在 M1 分两段做完：未变；B6 在 M1 分两段做完但晚完工：实绩变化、换设备 0（同机连续两段折叠）。
    ⑤ B7 现场报工没填设备：实绩变化并标换设备待核，不计换设备。

    建稿后有了报工，方案要重新核对才能采用；报工没填设备也要先到现场补齐。现场给 B7 补上原计划的 M1 后刷新草稿：
    试调改动照样重放，B7 回到未变，其余判定不变；刷新后的草稿、保存后重开、采用后的历史同数。"""
    case = trial_case
    ops = {"B1": [case.op_id]}
    for code in ("B2", "B3", "B4", "B5", "B6", "B7"):
        case.batch(code)
        ops[code] = [case.operation(code, seq, unit_us=HOUR_US) for seq in (1, 2)]
    day = dict(zip(sorted(ops), ("2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04", "2026-09-07", "2026-09-08",
                                 "2026-09-09")))
    rows = [
        {"op_id": op_id, "machine_id": "M3" if code == "B2" else "M1", "operator_id": "O3" if code == "B2" else "O1",
         "start_time": f"{day[code]}T{hour:02d}:00:00", "end_time": f"{day[code]}T{hour + 3:02d}:00:00"}
        for code, ids in ops.items() for op_id, hour in zip(ids, (8, 11 if code == "B2" else 13))
    ]
    publish_official_plan(case.conn, 1, rows)
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="one-a-create-000001")
    first = {code: next(task for task in draft["tasks"] if task["batch_id"] == code and task["sequence"] == 1)
             for code in ("B1", "B2")}
    moved = move(case, draft, first["B1"]["operation_ref"], machine="M2", operator="O2", start=day["B1"] + "T08:00:00",
                 key="one-a-move-b1-00001")
    cascaded = service(case.conn).change(moved["draft_ref"], {
        "task_ref": first["B2"]["task_ref"], "machine_ref": case.ref("machine", "M3"),
        "operator_ref": case.ref("operator", "O3"), "start": day["B2"] + "T09:00:00", "cascade_downstream": True,
    }, moved["write_context"]["write_token"], "one-a-move-b2-00001")
    assert cascaded["ok"] is True, cascaded

    def report(code, quantity, start, end, machine, operator):
        outcome = case.command("create", case.task(1, ops[code][0]), case.values(
            quantity, actual_start=f"{day[code]}T{start}:00", actual_end=f"{day[code]}T{end}:00",
            effective_processing_hours=int(end[:2]) - int(start[:2]),
            actual_machine_ref=None if machine is None else case.ref("machine", machine),
            actual_operator_ref=case.ref("operator", operator)))
        assert outcome["result"] == "committed", outcome
        return outcome["data"]["rows"][0]

    report("B3", 3, "08:00", "11:00", "M2", "O2")
    for start, end, machine, operator in (("08:00", "09:00", "M1", "O1"), ("09:00", "10:00", "M2", "O2"),
                                          ("10:00", "11:00", "M1", "O1")):
        report("B4", 1, start, end, machine, operator)
    report("B5", 1, "08:00", "09:00", "M1", "O1")
    report("B5", 2, "09:00", "11:00", "M1", "O1")
    report("B6", 1, "08:00", "10:00", "M1", "O1")
    report("B6", 2, "10:00", "12:00", "M1", "O1")
    unrecorded = report("B7", 3, "08:00", "11:00", None, "O1")

    edit, actual, same = (True, "trial_edit", False), (True, "execution_change", False), (False, "unchanged", False)
    expected_tasks = {
        "B1 · Turning 1": edit, "B2 · Turning 1": edit, "B2 · Turning 2": edit, "B3 · Turning 1": actual,
        "B4 · Turning 1": actual, "B5 · Turning 1": same, "B6 · Turning 1": actual,
        "B7 · Turning 1": (True, "execution_change", True),
        **{code + " · Turning 2": same for code in ("B3", "B4", "B5", "B6", "B7")},
    }
    expected_batches = {"B1": (1, 1), "B2": (2, 0), "B3": (1, 1), "B4": (1, 1), "B5": (0, 0), "B6": (1, 0), "B7": (1, 0)}
    stale = read_draft(case.conn, draft["draft_ref"])
    stale_saved = save_scenario(case.conn, stale, "方案 1A 五类场景", "one-a-save-0000001")
    assert _assert_change_surfaces([stale, stale_saved], tasks=expected_tasks, batches=expected_batches) == (7, 3)

    fixed = case.command("correct", unrecorded["report_ref"], {
        "original_revision_ref": unrecorded["revision_ref"], "actual_machine_ref": case.ref("machine", "M1"),
        "reason": "现场补填实际设备"})
    assert fixed["result"] == "committed", fixed
    trial = service(case.conn)
    preview = trial.preview_refresh(stale["draft_ref"])
    refreshed = trial.refresh(stale["draft_ref"], {}, preview["write_context"]["write_token"], "one-a-refresh-00001")
    assert refreshed["ok"] is True, refreshed
    fresh = read_draft(case.conn, refreshed["data"]["draft_ref"])
    fresh_saved = save_scenario(case.conn, fresh, "方案 1A 重新核对", "one-a-save-0000002")
    totals = _assert_change_surfaces([fresh, fresh_saved], tasks={**expected_tasks, "B7 · Turning 1": same},
                                     batches={**expected_batches, "B7": (0, 0)})
    assert totals == (6, 3)
    _adopt(case, fresh_saved["scenario_ref"], "one-a-adopt-000001")
    assert _history_change_counts(case) == totals


def _paused_candidate(case, batch, op_id, history_machine, key):
    """批次 ``batch`` 六件、只排它的工序 ``op_id``：正式版采用后在 ``history_machine`` 上报工 08–10 两件，再登记暂停让机；
    按暂停后的现场重排出候选，候选把余下四件从 10:00 起排回工序原本的设备（B1 每件 1 小时，排在 10–14 的 M1）。返回
    采用版本与候选。"""
    batch_command(case, batch, quantity=6)
    t_adopt, t_pause = datetime(2026, 9, 10, 7, 0), datetime(2026, 9, 10, 10, 0)
    settings = case.settings(batch, start_date="2026-09-10", end_date="2026-09-20")
    _, v1_cand = run_public(case, settings, now=t_adopt, run_key=key + "-v1-run-01")
    v1 = adopt_public(case, v1_cand, now=t_adopt, adopt_key=key + "-v1-adopt-01")
    report_internal(case, v1["version"], op_id, 2, start="2026-09-10T08:00:00", end="2026-09-10T10:00:00", hours=2.0,
                    machine=history_machine, operator="O" + history_machine[1:])
    paused = WorkbenchExecutionProgressService(case.conn, clock=lambda: t_pause).register_pause(
        op_ref(case.conn, op_id), {"reason": "让机转产", "declared_operator": "班长"}, request_key=key + "-pause-0001")
    assert paused["result"] == "committed", paused
    _, cand_ref = run_public(case, settings, now=t_pause, run_key=key + "-v2-run-01")
    return v1, cand_ref, t_pause


@pytest.mark.parametrize("source", ["candidate", "official"])
def test_untouched_paused_remainder_is_unchanged_until_its_remainder_moves(trial_case, source):
    """暂停让机的工序：08–10 已在 M1 报工、余段 10–14 仍排 M1。建稿后什么都没动时原侧与当前侧同从首段实绩开工，判未变、
    计 0；把余段拖到 13 点后判试调改动、计 1，换设备 0。候选与正式计划两种来源同一口径，保存后重开与采用后的历史同数。"""
    case = trial_case
    _v1, cand_ref, t_pause = _paused_candidate(case, "B1", case.op_id, "M1", "paused-same")
    if source == "candidate":
        base = {"base": {"candidate_ref": cand_ref}}
    else:
        base = {"base": {"plan_ref": adopt_public(case, cand_ref, now=t_pause, adopt_key="paused-same-v2-adopt-01")["plan_ref"]}}
    draft = create(case, base, key="paused-same-create-001")
    task, = draft["tasks"]
    assert task["occupancy"][0]["start"] == "2026-09-10T08:00:00" and (task["start"], task["end"]) == (
        "2026-09-10T10:00:00", "2026-09-10T14:00:00")
    label = "B1 · Turning 1"
    untouched = save_scenario(case.conn, draft, "未改动的暂停余段", "paused-same-save-0001")
    assert _assert_change_surfaces([draft, untouched], tasks={label: (False, "unchanged", False)},
                                   batches={"B1": (0, 0)}) == (0, 0)
    moved = changed(case, read_draft(case.conn, draft["draft_ref"]), start="2026-09-10T13:00:00", machine="M1",
                    operator="O1", key="paused-same-move-0001")
    moved_saved = save_scenario(case.conn, moved, "拖动暂停余段", "paused-same-save-0002")
    assert _assert_change_surfaces([moved, moved_saved], tasks={label: (True, "trial_edit", False)},
                                   batches={"B1": (1, 0)}) == (1, 0)
    _adopt(case, moved_saved["scenario_ref"], "paused-same-adopt-0001")
    assert _history_change_counts(case) == (1, 0)


def test_paused_remainder_returning_to_its_history_machine_is_one_machine_change(trial_case):
    """暂停前在 M2 做了 08–10，候选把余段排回 M1：原侧设备序列是 M2→M1。建稿后现场复工先在 M1 做 10–11、又回 M2 做
    11–12：现场序列 M2→M1→M2 与原侧用到的设备相同，但先后不同，按序列判换了设备，计 1（不是按用过哪几台设备判没换）。"""
    case = trial_case
    v1, cand_ref, _t_pause = _paused_candidate(case, "B1", case.op_id, "M2", "paused-return")
    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="paused-return-create-01")
    task, = draft["tasks"]
    assert [segment["machine_ref"] for segment in task["occupancy"]] == [case.ref("machine", "M2"), case.ref("machine", "M1")]
    for start, end, machine in (("10:00", "11:00", "M1"), ("11:00", "12:00", "M2")):
        report_internal(case, v1["version"], case.op_id, 1, start="2026-09-10T" + start + ":00",
                        end="2026-09-10T" + end + ":00", hours=1.0, machine=machine, operator="O" + machine[1:])
    reread = read_draft(case.conn, draft["draft_ref"])
    saved = save_scenario(case.conn, reread, "暂停余段现场回返", "paused-return-save-0001")
    assert _assert_change_surfaces([reread, saved], tasks={"B1 · Turning 1": (True, "execution_change", False)},
                                   batches={"B1": (1, 1)}) == (1, 1)


def test_zero_length_paused_remainder_reassigned_at_its_instant_is_one_machine_change(trial_case):
    """B2 只有一道真零工时工序（准备与单件工时都为 0，排在 M2）：暂停前在 M1 做了 08–10，候选把余段排成 M2 上 10:00 的
    零长点，原侧设备序列是 M1→M2，建稿后没动时判未变。试调把余段在原时刻改派到 M3：时间没变，当前侧序列 M1→M3，判试调
    改动、计 1 道、换设备 1。草稿、保存后重开、采用写进正式计划的 M3 与采用后的历史同数。"""
    case = trial_case
    case.batch("B2")
    point = case.operation("B2", setup_us=0, unit_us=0, machine_id="M2", operator_id="O2")
    case.conn.commit()
    _v1, cand_ref, _t_pause = _paused_candidate(case, "B2", point, "M1", "paused-point")
    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="paused-point-create-01")
    task, = draft["tasks"]
    instant = "2026-09-10T10:00:00"
    assert (task["start"], task["end"], task["machine_ref"]) == (instant, instant, case.ref("machine", "M2"))
    assert [segment["machine_ref"] for segment in task["occupancy"]] == [case.ref("machine", "M1")]
    label = "B2 · Turning 1"
    assert _assert_change_surfaces([draft], tasks={label: (False, "unchanged", False)}, batches={"B2": (0, 0)}) == (0, 0)
    moved = changed(case, draft, start=instant, machine="M3", operator="O3", key="paused-point-move-0001")
    assert (moved["tasks"][0]["start"], moved["tasks"][0]["end"]) == (instant, instant)
    saved = save_scenario(case.conn, moved, "零长暂停余段改派", "paused-point-save-0001")
    assert _assert_change_surfaces([moved, saved], tasks={label: (True, "trial_edit", False)},
                                   batches={"B2": (1, 1)}) == (1, 1)
    version = _adopt(case, saved["scenario_ref"], "paused-point-adopt-0001")
    assert tuple(case.conn.execute("SELECT machine_id,start_time,end_time FROM Schedule WHERE version=? AND op_id=?",
                                   (version, point)).fetchone()) == ("M3", instant, instant)
    assert _history_change_counts(case) == (1, 1)


def _point_remainder_after_early_reports(case, reports, key):
    """B2 六件、只有一道真零工时工序（排在 M2）：v1 在 9 月 10 日 07:00 按 11 日起的窗口排成 11 日 08:00 的零长点并采用，
    随即从 v1 建一份稿；10 日现场在 M2 上提前按 ``reports``（每笔 ``(件数, 开工, 完工)``）报工，10:00 登记暂停让机，
    再按暂停后的现场从 10 日重排出候选，余下件数排成 M2 上 10:00 的零长点。返回工序、报工前的 v1 旧稿、候选与暂停时刻。"""
    case.batch("B2")
    point = case.operation("B2", setup_us=0, unit_us=0, machine_id="M2", operator_id="O2")
    case.conn.commit()
    batch_command(case, "B2", quantity=6)
    t_adopt, t_pause = datetime(2026, 9, 10, 7, 0), datetime(2026, 9, 10, 10, 0)
    _, v1_cand = run_public(case, case.settings("B2", start_date="2026-09-11", end_date="2026-09-20"), now=t_adopt,
                            run_key=key + "-v1-run-01")
    v1 = adopt_public(case, v1_cand, now=t_adopt, adopt_key=key + "-v1-adopt-01")
    assert tuple(case.conn.execute("SELECT machine_id,start_time,end_time FROM Schedule WHERE version=? AND op_id=?",
                                   (v1["version"], point)).fetchone()) == (
        "M2", "2026-09-11T08:00:00", "2026-09-11T08:00:00")
    stale = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key=key + "-stale-create-01")
    for quantity, start, end in reports:
        report_internal(case, v1["version"], point, quantity, start="2026-09-10T" + start + ":00",
                        end="2026-09-10T" + end + ":00", hours=int(end[:2]) - int(start[:2]), machine="M2",
                        operator="O2")
    paused = WorkbenchExecutionProgressService(case.conn, clock=lambda: t_pause).register_pause(
        op_ref(case.conn, point), {"reason": "让机转产", "declared_operator": "班长"}, request_key=key + "-pause-0001")
    assert paused["result"] == "committed", paused
    settings = case.settings("B2", start_date="2026-09-10", end_date="2026-09-20")
    _, cand_ref = run_public(case, settings, now=t_pause, run_key=key + "-v2-run-01")
    return point, stale, cand_ref, t_pause


@pytest.mark.parametrize("source", ["candidate", "official"])
@pytest.mark.parametrize(("reports", "history"), [
    (((2, "08:00", "08:00"),), []),
    (((1, "08:00", "08:00"), (1, "09:00", "10:00")), [("2026-09-10T09:00:00", "2026-09-10T10:00:00")]),
], ids=["point_only", "point_then_positive"])
def test_point_report_before_pause_starts_both_sides_at_the_first_actual_start(trial_case, source, reports, history):
    """暂停前的报工以一笔 08:00 的零时长点报工开头（只此一笔，或之后再在 09–10 报一笔正时长）：点报工开了工，却不占
    历史段。首开时刻与历史段各自独立保存，原侧与当前侧同按首开时刻 08:00 开工（正式计划为余段冻结首开时刻，不从历史段
    反推）：从候选或采用成 v2 的正式计划建稿，什么都没动时草稿、保存后重开、采用后的历史都判未变、计 0；把余段拖到
    13:00 判试调改动、计 1 道、换设备 0；按采用写出的正式计划再建稿仍判未变。报工前从 v1（排在 11 日）建的旧稿重读时，
    现场 10 日 08:00 提前开工是实绩变化、计 1 道、换设备 0。"""
    case = trial_case
    point, stale, cand_ref, t_pause = _point_remainder_after_early_reports(case, reports, "early-point-" + source)
    label = "B2 · Turning 1"
    reread = read_draft(case.conn, stale["draft_ref"])
    reread_saved = save_scenario(case.conn, reread, "提前点报工后暂停", "early-point-stale-save-01")
    assert _assert_change_surfaces([reread, reread_saved], tasks={label: (True, "execution_change", False)},
                                   batches={"B2": (1, 0)}) == (1, 0)

    if source == "candidate":
        base = {"base": {"candidate_ref": cand_ref}}
    else:
        base = {"base": {"plan_ref": adopt_public(case, cand_ref, now=t_pause, adopt_key="early-point-v2-adopt-01")[
            "plan_ref"]}}
    draft = create(case, base, key="early-point-create-0001")
    task, = draft["tasks"]
    instant = "2026-09-10T10:00:00"
    assert (task["start"], task["end"], task["machine_ref"]) == (instant, instant, case.ref("machine", "M2"))
    assert [(segment["start"], segment["end"]) for segment in task["occupancy"]] == history
    untouched = save_scenario(case.conn, draft, "未改动的点报工暂停余段", "early-point-save-000001")
    same = {label: (False, "unchanged", False)}
    assert _assert_change_surfaces([draft, untouched], tasks=same, batches={"B2": (0, 0)}) == (0, 0)
    moved = changed(case, read_draft(case.conn, draft["draft_ref"]), start="2026-09-10T13:00:00", machine="M2",
                    operator="O2", key="early-point-move-000001")
    moved_saved = save_scenario(case.conn, moved, "拖动点报工暂停余段", "early-point-save-000002")
    assert _assert_change_surfaces([moved, moved_saved], tasks={label: (True, "trial_edit", False)},
                                   batches={"B2": (1, 0)}) == (1, 0)
    version = _adopt(case, untouched["scenario_ref"], "early-point-adopt-000001")
    assert _history_change_counts(case) == (0, 0)
    readopted = create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key="early-point-v3-create-01")
    assert _assert_change_surfaces([readopted], tasks=same, batches={"B2": (0, 0)}) == (0, 0)


def test_zero_qty_point_report_paused_remainder_exposes_effort_across_plan_reads(trial_case):
    """6 件零工时工序在 08:00 报 0 件点报工后登记暂停：无冻结历史实占段且 remaining_quantity == quantity == 6，
    仅靠 Schedule.pause_ref 唯一事实源即可识别为暂停余段，在 V2 无窗/有窗 /workspace、/tasks 与 V3 无窗/有窗
    /baseline 的 before 与范围外 after 中全部精确透出 (slot_quantity=6, required_standard_hours=0.0)。"""
    case = trial_case
    point, _stale, v2_cand, t_pause = _point_remainder_after_early_reports(
        case, ((0, "08:00", "08:00"),), "zero-qty-paused-effort"
    )
    v2 = adopt_public(case, v2_cand, now=t_pause, adopt_key="zero-qty-paused-v2-adopt-01")
    pause_ref, qty, rem_qty = case.conn.execute(
        "SELECT pause_ref, quantity, remaining_quantity FROM Schedule WHERE version=? AND op_id=?",
        (v2["version"], point),
    ).fetchone()
    assert pause_ref is not None and (qty, rem_qty) == (6, 6)
    assert (
        case.conn.execute(
            "SELECT COUNT(*) FROM ScheduleFrozenSegments WHERE version=?", (v2["version"],)
        ).fetchone()[0]
        == 0
    )

    _, v3_cand = run_public(
        case,
        case.settings("B2", start_date="2026-09-12", end_date="2026-09-20"),
        now=t_pause,
        run_key="zero-qty-paused-v3-run-01",
    )
    v3 = adopt_public(case, v3_cand, now=t_pause, adopt_key="zero-qty-paused-v3-adopt-01")

    api = make_api(case.path)
    window = {"range_start": "2026-09-10T00:00:00", "range_end": "2026-09-11T00:00:00"}
    for query in ({}, window):
        ws_res = api.read("/" + v2["plan_ref"] + "/workspace", **query)
        ws_task, = ws_res["data"]["tasks"]
        assert (ws_task["slot_quantity"], ws_task["required_standard_hours"]) == (6, 0.0), (query, ws_task)
        tasks_res = api.read(
            "/" + v2["plan_ref"] + "/tasks",
            snapshot_ref=ws_res["meta"]["snapshot_ref"],
            **query,
        )
        page_task, = tasks_res["data"]["tasks"]
        assert (page_task["slot_quantity"], page_task["required_standard_hours"]) == (6, 0.0), (query, page_task)

    v3_ws_full = api.read("/" + v3["plan_ref"] + "/workspace")
    full_item, = api.read(
        "/" + v3["plan_ref"] + "/baseline",
        snapshot_ref=v3_ws_full["meta"]["snapshot_ref"],
    )["data"]["items"]
    assert (full_item["before"]["slot_quantity"], full_item["before"]["required_standard_hours"]) == (6, 0.0)

    v3_ws_win = api.read("/" + v3["plan_ref"] + "/workspace", **window)
    windowed_item, = api.read(
        "/" + v3["plan_ref"] + "/baseline",
        snapshot_ref=v3_ws_win["meta"]["snapshot_ref"],
        **window,
    )["data"]["items"]
    assert windowed_item["before_in_scope"] is True
    assert windowed_item["after_in_scope"] is False
    assert (windowed_item["before"]["slot_quantity"], windowed_item["before"]["required_standard_hours"]) == (6, 0.0)
    assert (windowed_item["after"]["slot_quantity"], windowed_item["after"]["required_standard_hours"]) == (6, 0.0)


def test_two_point_reports_at_one_instant_align_on_the_primary_report_everywhere(trial_case):
    """B2 第 1 道是真零工时工序、第 2 道 1 小时一件（不报工让批次不结案），都排在 M2。v1 采用后先建一份稿（第 1 道没有
    完工锚），现场随后在第 1 道排定的同一时刻报两笔纯点报工：先 M2 一件、再 M3 两件。整道完工没有正时长段，资源取首条
    主报工 M2，与正式计划和候选归档同一口径：旧稿重读、保存后重开、从同一 v1 重建的稿、新候选建的稿与采用为 v2 后建的
    稿，第 1 道都在 M2 的这一刻，两道都判未变、计 0。"""
    case = trial_case
    case.batch("B2")
    point = case.operation("B2", setup_us=0, unit_us=0, machine_id="M2", operator_id="O2")
    case.operation("B2", 2, unit_us=HOUR_US, machine_id="M2", operator_id="O2")
    case.conn.commit()
    settings = case.settings("B2", start_date="2026-09-10", end_date="2026-09-20")
    t_adopt, t_rerun = datetime(2026, 9, 10, 7, 0), datetime(2026, 9, 10, 9, 0)
    _, v1_cand = run_public(case, settings, now=t_adopt, run_key="point-pair-v1-run-01")
    v1 = adopt_public(case, v1_cand, now=t_adopt, adopt_key="point-pair-v1-adopt-01")
    instant, instant_end = case.conn.execute("SELECT start_time,end_time FROM Schedule WHERE version=? AND op_id=?",
                                             (v1["version"], point)).fetchone()
    assert instant == instant_end
    v1_base = {"base": {"plan_ref": v1["plan_ref"]}}
    stale = create(case, v1_base, key="point-pair-stale-create-01")
    for quantity, machine in ((1, "M2"), (2, "M3")):
        report_internal(case, v1["version"], point, quantity, start=instant, end=instant, hours=0, machine=machine,
                        operator="O" + machine[1:])

    reread = read_draft(case.conn, stale["draft_ref"])
    saved = save_scenario(case.conn, reread, "两笔同刻点报工", "point-pair-save-000001")
    rebuilt = create(case, v1_base, key="point-pair-rebuilt-create-1")
    _, cand_ref = run_public(case, settings, now=t_rerun, run_key="point-pair-v2-run-01")
    from_candidate = create(case, {"base": {"candidate_ref": cand_ref}}, key="point-pair-cand-create-01")
    v2 = adopt_public(case, cand_ref, now=t_rerun, adopt_key="point-pair-v2-adopt-01")
    assert tuple(case.conn.execute("SELECT machine_id,start_time,end_time FROM Schedule WHERE version=? AND op_id=?",
                                   (v2["version"], point)).fetchone()) == ("M2", instant, instant)
    from_v2 = create(case, {"base": {"plan_ref": v2["plan_ref"]}}, key="point-pair-v2-create-0001")

    readings = [reread, saved, rebuilt, from_candidate, from_v2]
    for data in readings:
        task = next(task for task in data["tasks"] if task["sequence"] == 1)
        assert (task["start"], task["end"], task["machine_ref"]) == (instant, instant, case.ref("machine", "M2"))
    same = (False, "unchanged", False)
    assert _assert_change_surfaces(readings, tasks={"B2 · Turning 1": same, "B2 · Turning 2": same},
                                   batches={"B2": (0, 0)}) == (0, 0)


def _frozen_report_refs(case, version, operation_ref):
    """正式版 ``version`` 落库的排程行里这道工序冻结的首尾报工编号 ``(entry_report_ref, exit_report_ref)``。"""
    row = case.conn.execute(
        "SELECT entry_report_ref, exit_report_ref FROM Schedule WHERE version=? AND operation_ref=?",
        (version, operation_ref),
    ).fetchone()
    return row[0], row[1]


def _seed_row(case, version, op_id):
    """正式版 ``version`` 里这道工序排程行的起止、件数、剩余件数与区间来源。"""
    return tuple(case.conn.execute(
        "SELECT start_time,end_time,quantity,remaining_quantity,basis_kind FROM Schedule WHERE version=? AND op_id=?",
        (version, op_id)).fetchone())


def _both_adoption_previews(case, plan_ref, key):
    """从正式版 ``plan_ref`` 新建一份稿，两个采用入口各自预检：一步保存并采用对草稿预检，已保存方案采用对这份稿保存成
    的方案预检；两个采用服务都按场景时刻 ``NOW`` 读钟。返回 ``(草稿预检, 方案预检, 方案)``。"""
    draft = create(case, {"base": {"plan_ref": plan_ref}}, key=key + "-create-001")
    one_step = save_and_adopt_service(case.conn, clock=lambda: NOW).preview_save_and_adopt(
        draft["draft_ref"], expected_revision=draft["revision"])
    saved = save_scenario(case.conn, draft, "外协子报工时段核对", key + "-save-00001")
    return one_step, adoption_service(case.conn, clock=lambda: NOW).preview(saved["scenario_ref"]), saved


def _issue_codes(preview):
    return [row["code"] for row in preview["validation"]["issues"]]


def test_cross_version_swap_of_external_sub_reports_changes_only_exit_ref_and_is_adoptable_on_both_entries(trial_case):
    """B1 三道工序：第 1 道车削、第 2 道外协给 S1 热处理、第 3 道车削（不报工，批次不结案）。v1 采用后在 v1 的任务上
    报工：第 1 道 08–11 做完；外协分三笔各 1 件做完 R1 11–12、R2 12–13、R3 14–15。按现场重排采用为 v2，前两道成为完工
    种子，v2 外协节点冻结首尾报工 R1 / R3；随后钉死 B1，没有自由待排工序。
    从 v2 建稿什么都不改：一步保存并采用与已保存方案采用都拦为 scenario_nothing_to_adopt。
    在 v1 的任务上跨版更正，互换 R2 与 R3 的时段：整道仍 11–15、三件做完，首段仍是 R1，末段由 R3 变为 R2。从 v2 重新
    建稿后两个入口都放行；采用写出的 v3 外协节点首段不变、末段换成 R2，排程行起止与件数与 v2 相同。从 v3 再建稿，两个
    入口又都拦为 scenario_nothing_to_adopt。"""
    case = trial_case
    ext_op = external_operation(case)
    tail_op = case.operation("B1", seq=3, setup_us=0, unit_us=HOUR_US, machine_id="M2", operator_id="O2")
    case.conn.commit()
    ext_ref = op_ref(case.conn, ext_op)

    _, v1_cand = run_public(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"),
                            now=datetime(2026, 9, 9, 7, 0), run_key="ext-swap-v1-run-0001")
    v1 = adopt_public(case, v1_cand, now=datetime(2026, 9, 9, 7, 0), adopt_key="ext-swap-v1-adopt-001")
    report_internal(case, v1["version"], case.op_id, 3, start="2026-09-09T08:00:00", end="2026-09-09T11:00:00",
                    hours=3.0, machine="M1", operator="O1")

    def report_external(start, end):
        outcome = case.command("create", case.task(v1["version"], ext_op), case.external_values(
            1, actual_start="2026-09-09T" + start + ":00", actual_end="2026-09-09T" + end + ":00"))
        assert outcome["result"] == "committed", outcome
        return outcome["data"]["rows"][0]

    r1, r2, r3 = (report_external(start, end) for start, end in (("11:00", "12:00"), ("12:00", "13:00"),
                                                                  ("14:00", "15:00")))
    assert len({r1["report_ref"], r2["report_ref"], r3["report_ref"]}) == 3

    _, v2_cand = run_public(case, case.settings("B1", start_date="2026-09-10", end_date="2026-09-20"), now=NOW,
                            run_key="ext-swap-v2-run-0001")
    v2 = adopt_public(case, v2_cand, now=NOW, adopt_key="ext-swap-v2-adopt-001")
    v2_seed = _seed_row(case, v2["version"], ext_op)
    assert v2_seed == ("2026-09-09T11:00:00", "2026-09-09T15:00:00", 3, 0, "execution_seed")
    assert _seed_row(case, v2["version"], tail_op)[4] == "planned"
    v2_refs = _frozen_report_refs(case, v2["version"], ext_ref)
    assert v2_refs == (r1["report_ref"], r3["report_ref"])
    pinned = WorkbenchBatchPinService(case.conn).set_pin(case.ref("batch", "B1"), {"pinned": True},
                                                         request_key="ext-swap-pin-b1-0001")
    assert pinned["result"] == "committed", pinned

    # 1. 更正前：从 v2 原样建稿，两个采用入口都拦为没有可采用的调整。
    one_step, scenario, _saved = _both_adoption_previews(case, v2["plan_ref"], "ext-swap-before")
    for preview in (one_step, scenario):
        assert preview["validation"]["can_adopt"] is False
        assert _issue_codes(preview) == ["scenario_nothing_to_adopt"], preview["validation"]

    # 2. 在 v1 的任务上跨版更正，互换 R2 与 R3 的时段：整道起止、件数与完工不变，只有末段报工换了。
    def correct_period(report, start, end):
        outcome = case.command("correct", report["report_ref"], {
            "original_revision_ref": report["revision_ref"], "actual_start": "2026-09-09T" + start + ":00",
            "actual_end": "2026-09-09T" + end + ":00", "reason": "外协回单时段登记反了"})
        assert outcome["result"] == "committed", outcome
        corrected = outcome["data"]["rows"][0]
        assert corrected["report_ref"] == report["report_ref"]
        return corrected

    # 跨版更正外协报工每一步都不能改整道的实际起止（首开 11:00、完工 15:00），同工序时段也不能重叠：末段由 R3 交给 R2
    # 的那一步，R3 先退成 15:00 的零时长点（点报工不占时段），完工仍是 15:00。
    r3 = correct_period(r3, "15:00", "15:00")
    correct_period(r2, "14:00", "15:00")
    correct_period(r3, "12:00", "13:00")

    # 3. 更正后从 v2 重新建稿：两个入口都放行，采用写出的 v3 首段不变、末段换成 R2。
    one_step, scenario, saved = _both_adoption_previews(case, v2["plan_ref"], "ext-swap-after")
    for preview in (one_step, scenario):
        assert preview["validation"]["can_adopt"] is True, preview["validation"]
        assert "scenario_nothing_to_adopt" not in _issue_codes(preview)
    adopted = adoption_service(case.conn, clock=lambda: NOW).adopt(
        saved["scenario_ref"], scenario["write_context"]["write_token"], "ext-swap-v3-adopt-001", INTENT)
    assert adopted["result"] == "committed", adopted
    v3 = adopted["data"]["official_plan"]
    assert v3["version"] == v2["version"] + 1
    assert _seed_row(case, v3["version"], ext_op) == v2_seed
    v3_refs = _frozen_report_refs(case, v3["version"], ext_ref)
    assert v3_refs == (r1["report_ref"], r2["report_ref"])
    assert v3_refs[0] == v2_refs[0] and v3_refs[1] != v2_refs[1]

    # 4. 从 v3 再建稿：现场依据与正式计划又一致，两个入口都恢复拦截。
    one_step, scenario, _saved = _both_adoption_previews(case, v3["plan_ref"], "ext-swap-reopen")
    for preview in (one_step, scenario):
        assert preview["validation"]["can_adopt"] is False
        assert _issue_codes(preview) == ["scenario_nothing_to_adopt"], preview["validation"]

