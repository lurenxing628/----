"""Decision differences preserve factual coverage and saved selection identities."""

from contextlib import nullcontext
from datetime import datetime, timedelta

import pytest

from core.services.workbench.facts.candidate_facts import GenerationFacts
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.common_completed_delivery import common_completed_delivery_from_maps
from core.services.workbench.facts.decision_delivery import project_decision_delivery
from core.services.workbench.facts.decision_metrics import delivery_coverage, metric_definitions
from core.services.workbench.facts.decision_read_models import span_bounds
from core.services.workbench.run.decision import operation_change_metrics_from_sql, read_run_decision
from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.test_material_stage_release import add_requirement


def test_archive_builder_reuses_its_admission_scope_for_candidate_metrics(candidate_case, monkeypatch):
    from core.services.workbench.facts import decision_metrics, decision_read_model

    scopes = []
    original_summary = decision_read_model.project_candidate_summary

    def prepared_summary(*args, **kwargs):
        scopes.append(kwargs["operation_scope"])
        return original_summary(*args, **kwargs)

    def repeated_admission(*args, **kwargs):
        raise AssertionError("候选摘要重复派生本次已准备的准入集合")

    for name in ("admission_operation_refs", "admission_deferred_refs"):
        monkeypatch.setattr(decision_metrics, name, repeated_admission)
    monkeypatch.setattr(decision_read_model, "project_candidate_summary", prepared_summary)
    _, refs = compute(candidate_case)
    assert len(scopes) == len(refs) > 0
    assert all(scope is scopes[0] for scope in scopes)


def test_unspecified_due_is_excluded_while_invalid_due_keeps_delivery_unknown():
    facts = GenerationFacts.__new__(GenerationFacts)
    facts.__dict__.update(
        operations={"op-a": 1, "op-b": 2},
        entity_refs={("batch", "B1"): "batch-a", ("batch", "B2"): "batch-b"},
        tables={"BatchOperations": {1: {"id": 1, "batch_id": "B1"}, 2: {"id": 2, "batch_id": "B2"}},
                "Batches": {"B1": {"batch_id": "B1", "part_no": "P1", "part_name": "零件A", "quantity": 1, "priority": "normal",
                                   "due_date": "9999-12-31"},
                            "B2": {"batch_id": "B2", "part_no": "P2", "part_name": "零件B", "quantity": 1, "priority": "normal",
                                   "due_date": "2026-09-09"}}},
    )
    tasks = [{"row_ref": "row-a", "operation_ref": "op-a", "batch_ref": "batch-a", "start": "2026-09-10T08:00:00", "end": "2026-09-10T10:00:00"},
             {"row_ref": "row-b", "operation_ref": "op-b", "batch_ref": "batch-b", "start": "2026-09-10T08:00:00", "end": "2026-09-10T10:00:00"}]
    intervals = {
        "row-a": (datetime(2026, 9, 10, 8), datetime(2026, 9, 10, 10)),
        "row-b": (datetime(2026, 9, 10, 8), datetime(2026, 9, 10, 10)),
    }

    def evaluate():
        return delivery_coverage(project_decision_delivery(facts, tasks, ["batch-a", "batch-b"], deferred_ids=frozenset(), intervals=intervals, actual_ids=frozenset()))

    coverage, values = evaluate()
    assert coverage["state"] == "complete" and coverage["excluded_due_count"] == 1
    assert values["overdue_count"]["value"] == 1 and values["total_tardiness_hours"]["value"] == 10
    facts.tables["Batches"]["B2"]["due_date"] = "9999-12-31"
    _, values = evaluate()
    assert values["total_tardiness_hours"]["state"] == "not_applicable"
    assert values["total_tardiness_hours"]["value"] is None
    items = project_decision_delivery(facts, tasks, ["batch-a", "batch-b"], deferred_ids=frozenset(), intervals=intervals, actual_ids=frozenset())
    by_ref = {row["batch_ref"]: row for row in items}
    pair = common_completed_delivery_from_maps(by_ref, by_ref)
    common = pair["common_delivery"]
    assert common["before"]["excluded_due_count"] == common["after"]["excluded_due_count"] == 2
    assert common["delay_delta_hours"] is common["overdue_delta_count"] is None
    # 共同排齐的批次全部未填交期：交付差值改成“不适用”，原因只在共同结果里产一次，不进交给批次接口的 common_delivery。
    assert pair["delta_overrides"] == {"state": "not_applicable", "direction": "neutral", "reason": {
        "code": "common_due_unspecified", "message": "两份安排都已排齐工序的批次均未填写交期。"}}
    assert "delta_overrides" not in common
    facts.tables["Batches"]["B2"]["due_date"] = None
    coverage, values = evaluate()
    assert coverage["invalid_due_count"] == coverage["unknown_due_count"] == 1
    assert values["total_tardiness_hours"]["value"] is None
    items = project_decision_delivery(facts, tasks, ["batch-a", "batch-b"], deferred_ids=frozenset(), intervals=intervals, actual_ids=frozenset())
    by_ref = {row["batch_ref"]: row for row in items}
    pair = common_completed_delivery_from_maps(by_ref, by_ref)
    common = pair["common_delivery"]
    assert common["before"]["invalid_due_count"] == common["after"]["unknown_due_count"] == 1
    assert common["delay_delta_hours"] is common["overdue_delta_count"] is None
    # 含交期格式有误的批次：只换原因，差值的状态与方向照 metric_delta 原样。
    assert pair["delta_overrides"] == {"reason": {
        "code": "common_due_invalid", "message": "两份安排都已排齐工序的批次里有交期格式有误的，无法比较交期。"}}


def test_point_operation_compares_and_drills_by_its_saved_instant(candidate_case):
    """零工时工序是一个时刻：同次候选比较两侧安排相同就持平；资源下钻按保存的时刻，时刻落在范围终点也留在下钻范围内。
    含零工时工序的方案不能采用，正式计划里没有这种时刻。"""
    case = candidate_case
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0,unit_hours=0 WHERE id=?", (case.op_id,))
    case.conn.commit()
    run_ref, refs = compute(case)
    selected = refs[0]
    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(selected_candidate_ref=selected, reference_candidate_ref=selected),
        )
        (point,) = source.analysis_tasks(selected)
        point_time = source.task_intervals(selected)[point["row_ref"]][0]
        assert point["start"] == point["end"] == point_time.isoformat()
        values = operation_change_metrics_from_sql(source, selected)
        assert values["changed_operation_count"]["value"] == values["machine_change_count"]["value"] == 0
        assert values["changed_operation_count"]["unknown_count"] == 0
        window = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(
                selected_candidate_ref=selected,
                reference_candidate_ref=selected,
                range_start=(point_time - timedelta(hours=1)).isoformat(),
                range_end=point["start"],
            ),
        )
        # 时刻不占资源，不进共同资源目录；下钻仍定位到它安排的设备。
        assert all(row["ref"] != point["machine"]["ref"] for row in window.resource_catalog)
        machine = {"kind": "machine", "ref": point["machine"]["ref"]}
        target = window.resources.drill(
            "reference",
            machine,
            task_bounds=span_bounds([(point_time, point_time)]),
            window_bounds=window.window_bounds,
        )
    assert target is not None
    assert target["range_end"] == (point_time + timedelta(microseconds=1)).isoformat()
    assert target["candidate_ref"] == target["reference_candidate_ref"] == selected and "reference_view" not in target


def test_material_ready_after_formal_adoption_compares_delivery_without_equating_work(candidate_case):
    case = candidate_case
    second = case.operation(seq=2)
    add_requirement(case, second, [])
    _, original = compute(case, case.settings(material_strategy="stage"))
    service(case.conn).adopt(original[0], preview(case, original[0]), "decision-stage-adoption-01", INTENT)
    case.conn.execute("UPDATE BatchMaterials SET available_qty=required_qty")
    case.conn.commit()
    accepted = case.accept(settings=case.settings(material_strategy="stage"), key="decision-ready-run-000001")
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    data, _ = read_run_decision(
        case.conn,
        result["run_ref"],
        bind_snapshot=lambda scope, state: state,
        admitted_query=admit_decision_query(comparison_mode="admission_official"),
    )
    assert data["baseline"]["coverage"]["schedulable"]["state"] == "complete"
    assert data["baseline"]["coverage"]["delivery"]["deferred_batch_count"] == 1
    for row in data["candidates"]:
        assert row["coverage"]["schedulable"]["state"] == "complete"
        assert row["coverage"]["delivery"]["complete_batch_count"] == 1
        assert row["coverage"]["schedulable"]["scheduled_count"] == 2
        for key in ("makespan_hours", "type_changeover_count"):
            assert row["deltas"][key]["state"] == "different_coverage"
            assert row["deltas"][key]["value"] is None
        assert row["deltas"]["changeover_count"]["state"] == "unavailable"
    original_label = metric_definitions()[0]["label"]
    mutated = metric_definitions()
    mutated[0]["label"] = "mutated-direct-label"
    assert metric_definitions()[0]["label"] == original_label
    data["metric_definitions"][0]["label"] = "mutated-response-label"
    assert metric_definitions()[0]["label"] == original_label


def test_weighted_tardiness_coverage_excludes_closed_out_batches(candidate_case):
    """已结案晚交批次未参与算法求解，不计入 weighted_tardiness_hours 的 covered_batch_refs 与 total_count。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", unit_hours=1.0)
    case.conn.commit()

    adopter = service(case.conn)
    _, v1_cands = compute(case, case.settings("B1", "B2", start_date="2026-09-09"))
    v1 = adopter.adopt(v1_cands[0], preview(case, v1_cands[0]), "metrics-closeout-v1", INTENT)["data"]["official_plan"]
    # B1 交期 09-08（截止 09-09T00:00），于 09-09T10:00 完工，实际超期 10 小时，且早于下一轮起日 09-10。
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0),
    )

    from core.services.workbench.facts.candidate_store import CandidateStore

    accepted = case.accept(key="metrics-closeout-run-02", settings=case.settings("B1", "B2", start_date="2026-09-10"))
    run_ref = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))["run_ref"]
    data, _ = read_run_decision(
        case.conn,
        run_ref,
        bind_snapshot=lambda scope, state: state,
        admitted_query=admit_decision_query(comparison_mode="admission_official"),
    )
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")
    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(comparison_mode="admission_official"),
        )
        for cand in data["candidates"]:
            saved_metrics = source.saved_candidate(cand["candidate_ref"])["metrics"]
            wt = saved_metrics["weighted_tardiness_hours"]
            assert wt["value"] == 0.0
            assert wt["total_count"] == 1
            assert wt["known_count"] == 1
            assert wt["unknown_count"] == 0
            assert wt["covered_batch_refs"] == [b2_ref]
            # 全批归档交付（total_tardiness_hours）仍忠实计入已结案 B1 的 10 小时实际拖期。
            td = saved_metrics["total_tardiness_hours"]
            assert td["value"] == 10.0
            assert td["total_count"] == 2
            assert td["covered_batch_refs"] == sorted([b1_ref, b2_ref])
            assert td["closed_out_batch_refs"] == [b1_ref]
            # 交付汇总区分方案排齐与结案退出，且覆盖状态仍为 complete。
            delivery_cov = cand["coverage"]["delivery"]
            assert delivery_cov["state"] == "complete"
            assert delivery_cov["complete_batch_count"] == 1
            assert delivery_cov["closed_out_batch_count"] == 1
            assert delivery_cov["incomplete_batch_count"] == 0
            # 对比排产时正式基准（B1 为计划行、closed_out_batch_refs=[]）时，跨口径交付差值为 different_coverage / None / neutral。
            for key in ("overdue_count", "total_tardiness_hours"):
                assert "closed_out_batch_refs" not in cand["metrics"][key]
                assert cand["deltas"][key]["state"] == "different_coverage"
                assert cand["deltas"][key]["value"] is None
                assert cand["deltas"][key]["direction"] == "neutral"
            # 共同完成交付与排齐集合排除已结案退出实绩 B1，只包含候选真正排齐的活跃批次 B2。
            common = source.completion.common(cand["candidate_ref"])
            assert common["common_completed_batch_refs"] == [b2_ref]
            assert common["common_delivery"]["delay_delta_hours"] == 0.0
            scope = source.completion.scope(cand["candidate_ref"])
            assert scope["complete_batch_refs"] == [b2_ref]
            assert scope["closed_out_batch_refs"] == [b1_ref]
            assert scope["incomplete_batch_refs"] == []
    # 同轮候选互比（双方结案集合一致）仍正常比较，差值为 0 / equal。
    ref_cand = data["candidates"][0]["candidate_ref"]
    cand_cmp, _ = read_run_decision(
        case.conn,
        run_ref,
        bind_snapshot=lambda scope, state: state,
        admitted_query=admit_decision_query(comparison_mode="candidates", reference_candidate_ref=ref_cand),
    )
    self_row = next(row for row in cand_cmp["candidates"] if row["candidate_ref"] == ref_cand)
    for key in ("overdue_count", "total_tardiness_hours"):
        assert self_row["deltas"][key]["state"] == "comparable"
        assert self_row["deltas"][key]["value"] == 0.0
        assert self_row["deltas"][key]["direction"] == "equal"


def test_decision_export_skips_arranged_resources_when_resource_filter_absent(candidate_case, monkeypatch):
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.run.decision_queries import decision_export_items, normalize_filters

    case = candidate_case
    run_ref, refs = compute(case)
    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(selected_candidate_ref=refs[0], reference_candidate_ref=refs[0]),
        )
        called = []
        original = source.arranged_resources

        def tracked(view, kinds):
            called.append((view, kinds))
            return original(view, kinds)

        monkeypatch.setattr(source, "arranged_resources", tracked)
        items, resource = decision_export_items(source, "operations", normalize_filters("operations"))
        assert len(items) == 1 and resource is None
        assert called == []

        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            decision_export_items(
                source,
                "operations",
                normalize_filters("operations", resource_ref="0" * 48),
            )
        assert exc_info.value.status == 404
        assert len(called) == 1
