"""Decision differences preserve factual coverage and saved selection identities."""

import sys
from contextlib import nullcontext
from datetime import datetime, timedelta

import pytest

from core.models.batch import parse_stored_due_date
from core.models.duration import HOUR_US
from core.services.workbench.facts.candidate_delivery import closed_out_delivery
from core.services.workbench.facts.candidate_facts import GenerationFacts
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.common_completed_delivery import (
    common_completed_delivery_with_comparability,
)
from core.services.workbench.facts.decision_delivery import admit_decision_delivery
from core.services.workbench.facts.decision_metrics import delivery_coverage, metric_definitions, metric_difference
from core.services.workbench.facts.decision_read_models import span_bounds
from core.services.workbench.facts.delivery_projection import DeliveryRequest
from core.services.workbench.facts.production_capture import ProductionFactsCapture, resolve_active_scope
from core.services.workbench.run.decision import load_run_decision, operation_change_metrics_from_sql
from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute, compute_two_objectives
from tests.workbench.run_decision_support import read_view, snapshot_source
from tests.workbench.test_material_stage_release import add_requirement


def test_saved_hours_differences_subtract_restored_microseconds():
    """方案对比与历史对照共用的差值：总拖期 41.2 → 40.8 小时、设备班内已占 6.1 → 5.7 小时都按保存的整数微秒相减，
    严格是 -0.4；资源占用比例按分子/分母微秒经 Fraction 精确相减，同班表 6.1/8 → 5.7/8 严格是 -0.05，
    2.4/6 → 4.8/6 严格是 0.4。"""
    by_key = {row["key"]: row for row in metric_definitions()}

    def hours(value):
        return {"value": value, "value_us": round(value * HOUR_US)}

    def ratio(numerator, denominator):
        return {"value": numerator / denominator, "numerator_hours": numerator, "denominator_hours": denominator,
                "numerator_us": round(numerator * HOUR_US), "denominator_us": round(denominator * HOUR_US)}

    assert metric_difference(by_key["total_tardiness_hours"], hours(40.8), hours(41.2)) == -0.4
    assert metric_difference(by_key["machine_occupied_hours"], hours(5.7), hours(6.1)) == -0.4
    ratio_def = by_key["machine_utilization_ratio"]
    step = metric_difference(ratio_def, ratio(5.7, 8.0), ratio(6.1, 8.0))
    assert step == -0.05 and repr(step) == "-0.05"
    exact_6h = metric_difference(ratio_def, ratio(4.8, 6.0), ratio(2.4, 6.0))
    assert exact_6h == 0.4 and repr(exact_6h) == "0.4"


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


def test_admitted_due_dates_and_closed_out_work_are_prepared_once_per_source(candidate_case, monkeypatch):
    """同一份受理事实里，每个受理批头的交期只由受理事实解析一次：首版排产没有正式基准，受理时的原安排一侧和排队时
    同次候选比较的空参照都是无基准交付，也走这份缓存。建读模型时结案完工分组在候选循环外只建一次，各候选卡共用。"""
    from core.services.workbench.facts import candidate_facts, decision_read_model

    parsed, closed_outs, shared = [], [], []

    def counted_parse(module):
        def parse(raw):
            parsed.append(module)
            return parse_stored_due_date(raw)

        return parse

    # 工作台服务层里凡是直接拿这个解析函数的模块都计数，绕开受理事实缓存另行解析的路径也逃不掉。
    for name, module in tuple(sys.modules.items()):
        if name.startswith("core.services.workbench.") and vars(module).get("parse_stored_due_date") is parse_stored_due_date:
            monkeypatch.setattr(module, "parse_stored_due_date", counted_parse(name))
    build_closed_out, admit_delivery = decision_read_model.closed_out_delivery, decision_read_model.admit_decision_delivery

    def counted_closed_out(*args, **kwargs):
        closed_outs.append(build_closed_out(*args, **kwargs))
        return closed_outs[-1]

    def candidate_delivery(*args, **kwargs):
        shared.append(kwargs["closed_out"])
        return admit_delivery(*args, **kwargs)

    monkeypatch.setattr(decision_read_model, "closed_out_delivery", counted_closed_out)
    monkeypatch.setattr(decision_read_model, "admit_decision_delivery", candidate_delivery)
    case = candidate_case
    _, refs = compute_two_objectives(case)
    batch_codes = ("B1", "B2", "B3", "B4")
    once = [candidate_facts.__name__] * len(batch_codes)
    # 受理与计算各有一份受理事实，各把四个受理批头的交期解析一次；两张候选卡共用一份结案完工分组。
    assert parsed == once * 2
    assert len(closed_outs) == 1 and len(shared) == len(refs) == 2
    assert all(item is closed_outs[0] for item in shared)
    parsed.clear()
    queued = case.accept(key="decision-unbased-due-once", settings=case.settings(*batch_codes))["run_ref"]
    assert parsed == once
    parsed.clear()
    with snapshot_source(case.conn, queued, admitted_query=admit_decision_query()) as source:
        batch_refs = source.batch_refs
    # 无基线参照的交付是内核调用，在读快照之外投影。
    delivery = source.delivery("reference")
    assert len(batch_refs) == len(batch_codes) and [row["batch_ref"] for row in delivery] == batch_refs
    assert all("no_admission_baseline" in row["issues"] for row in delivery)
    assert parsed == once


def test_unspecified_due_is_excluded_while_invalid_due_keeps_delivery_unknown(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='9999-12-31' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-09")
    op_b2 = case.operation("B2")
    case.conn.commit()
    batch_refs = [case.ref("batch", "B1"), case.ref("batch", "B2")]

    def capture_facts() -> GenerationFacts:
        capture = ProductionFactsCapture(case.conn)
        capture.bind_scope(resolve_active_scope(case.conn, batch_refs=batch_refs))
        archive = capture.scoped_archive(capture.prepare_scoped_archive(batch_refs, baseline_version=None, busy_operations={}))
        return GenerationFacts({"facts": archive, "execution": []})

    facts = capture_facts()
    op_a_ref, op_b_ref = facts.operation_refs[case.op_id], facts.operation_refs[op_b2]
    tasks = [
        {"row_ref": "row-a", "operation_ref": op_a_ref, "batch_ref": batch_refs[0],
         "start": "2026-09-10T08:00:00", "end": "2026-09-10T10:00:00"},
        {"row_ref": "row-b", "operation_ref": op_b_ref, "batch_ref": batch_refs[1],
         "start": "2026-09-10T08:00:00", "end": "2026-09-10T10:00:00"},
    ]
    intervals = {
        "row-a": (datetime(2026, 9, 10, 8), datetime(2026, 9, 10, 10)),
        "row-b": (datetime(2026, 9, 10, 8), datetime(2026, 9, 10, 10)),
    }

    def project(target_facts):
        """The rows, their summary and each batch's comparability with itself, from one delivery request."""
        request = DeliveryRequest()
        indices = admit_decision_delivery(
            request, target_facts, tasks, batch_refs, deferred_refs=frozenset(), incomplete_batch_ids=frozenset(),
            intervals=intervals, closed_out=closed_out_delivery(target_facts, frozenset()), actual_refs=frozenset(),
        )
        pairs, group = [request.pair(index, index) for index in indices], request.summary(indices)
        projected = request.project()
        items = projected.rows(indices)
        comparable = {row["batch_ref"]: projected.impact(index, pair)["comparison"][0]
                      for row, index, pair in zip(items, indices, pairs)}
        return items, projected.summary(group), comparable

    items, summary, _comparable = project(facts)
    coverage, values = delivery_coverage(summary, items)
    assert coverage["state"] == "complete" and coverage["excluded_due_count"] == 1
    assert values["overdue_count"]["value"] == 1 and values["total_tardiness_hours"]["value"] == 10
    case.conn.execute("UPDATE Batches SET due_date='9999-12-31' WHERE batch_id='B2'")
    case.conn.commit()
    facts = capture_facts()
    items, summary, comparable = project(facts)
    _, values = delivery_coverage(summary, items)
    assert values["total_tardiness_hours"]["state"] == "not_applicable"
    assert values["total_tardiness_hours"]["value"] is None
    by_ref = {row["batch_ref"]: row for row in items}
    pair = common_completed_delivery_with_comparability(
        by_ref, by_ref, comparable
    )
    common = pair["common_delivery"]
    assert common["before"]["excluded_due_count"] == common["after"]["excluded_due_count"] == 2
    assert common["delay_delta_hours"] is common["overdue_delta_count"] is None
    # 共同排齐的批次全部未填交期：两条交付差值定型为“不适用”，公开摘要带同一原因。
    unspecified = {"code": "common_due_unspecified", "message": "两份安排都已排齐工序的批次均未填写交期。"}
    for delta in pair["metric_deltas"].values():
        assert (delta["state"], delta["value"], delta["direction"], delta["reason"]) == (
            "not_applicable", None, "neutral", unspecified)
    assert common["state"] == "not_applicable" and common["reason"] == unspecified
    # 含已清空交期的批次（排产受理只放行这一种无效交期）：差值的状态与方向照 metric_delta 原样，原因码 common_due_invalid。
    case.conn.executemany("UPDATE Batches SET due_date=? WHERE batch_id=?", (("9999-12-31", "B1"), (None, "B2")))
    case.conn.commit()
    items, summary, comparable = project(capture_facts())
    coverage, values = delivery_coverage(summary, items)
    assert coverage["invalid_due_count"] == coverage["unknown_due_count"] == 1
    assert values["total_tardiness_hours"]["value"] is None
    by_ref = {row["batch_ref"]: row for row in items}
    pair = common_completed_delivery_with_comparability(
        by_ref, by_ref, comparable
    )
    common = pair["common_delivery"]
    assert common["before"]["invalid_due_count"] == common["after"]["unknown_due_count"] == 1
    assert common["delay_delta_hours"] is common["overdue_delta_count"] is None
    invalid = {"code": "common_due_invalid", "message": "两份安排都已排齐工序的批次里有未记录交期的，无法比较交期。"}
    for delta in pair["metric_deltas"].values():
        assert (delta["state"], delta["direction"], delta["reason"]) == ("unavailable", "neutral", invalid)
    assert common["reason"] == invalid


def test_point_operation_compares_and_drills_by_its_saved_instant(candidate_case):
    """零工时工序是一个时刻：同次候选比较两侧安排相同就持平；资源下钻按保存的时刻，时刻落在范围终点也留在下钻范围内。
    含零工时工序的方案不能采用，正式计划里没有这种时刻。"""
    case = candidate_case
    case.conn.execute("UPDATE BatchOperations SET setup_us=0,unit_us=0 WHERE id=?", (case.op_id,))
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
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    data, _ = read_view(load_run_decision,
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
    case.operation("B2", unit_us=HOUR_US)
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
    run_ref = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))["run_ref"]
    data, _ = read_view(load_run_decision,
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
            source.completion.materialize_common(cand["candidate_ref"])
    # 共同完成交付与排齐集合排除已结案退出实绩 B1，只包含候选真正排齐的活跃批次 B2（交期汇总是内核调用，在读快照之外投影）。
    for cand in data["candidates"]:
        common = source.completion.common(cand["candidate_ref"])
        assert common["common_completed_batch_refs"] == [b2_ref]
        assert common["common_delivery"]["delay_delta_hours"] == 0.0
        scope = source.completion.scope(cand["candidate_ref"])
        assert scope["complete_batch_refs"] == [b2_ref]
        assert scope["closed_out_batch_refs"] == [b1_ref]
        assert scope["incomplete_batch_refs"] == []
    # 同轮候选互比（双方结案集合一致）仍正常比较，差值为 0 / equal。
    ref_cand = data["candidates"][0]["candidate_ref"]
    cand_cmp, _ = read_view(load_run_decision,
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
    from core.services.workbench.run.decision_queries import (
        admit_detail_filters,
        decision_export_items,
        normalize_filters,
    )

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
        admitted = admit_detail_filters(source, "operations", normalize_filters("operations"))
        items = decision_export_items(source, admitted)
        assert len(items) == 1 and admitted.resource is None
        assert called == []

        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            admit_detail_filters(
                source,
                "operations",
                normalize_filters("operations", resource_ref="0" * 48),
            )
        assert exc_info.value.status == 404
        assert len(called) == 1
