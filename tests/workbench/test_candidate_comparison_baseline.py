"""Current comparison consumers share the assembled admission official source."""

from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta

import pytest

from core.models.workbench_run_baseline import RunCandidateBaselineScope, baseline_reason
from core.models.workbench_run_candidate import RunCandidateReadScope, local_time
from core.services.workbench.facts.candidate_read_source import read_candidate_source
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.run.candidate_analysis import read_candidate_analysis
from core.services.workbench.run.candidate_baseline import WorkbenchRunCandidateBaselineQueryService
from core.services.workbench.run.candidate_comparison import read_candidate_comparison
from core.services.workbench.run.decision_queries import decision_details, normalize_filters
from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import api
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import operation_ref
from tests.workbench.test_run_decision_api import decision_summary
from tests.workbench.test_run_decision_impact_api import detail


def run(case, key):
    accepted = case.accept(key="shared-formal-run-" + key, settings=case.settings("B1", "B2"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "complete", result
    return result["run_ref"], result["candidates"][0]["candidate_ref"]


def test_formal_versions_current_analysis_dashboard_and_decision_share_whole_batches(candidate_case):
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.batch("B2", due_date="2026-09-20")
    second_id = case.operation("B2", op_type_id="T2", op_type_name="Milling")
    case.conn.commit()
    case.config(sort_strategy="due_date_first")
    first_run, original = run(case, "original")
    initial, _ = read_candidate_analysis(case.conn, original, bind_snapshot=lambda scope, state: state)
    assert all(row["change_kinds"] == ["unknown"] for row in initial["batches"])
    # 首次排产没有正式计划：看板换设备摘要与差值读同一个未知指标，与候选分析同态同因。
    first_dashboard, *_ = read_candidate_comparison(case.conn, RunCandidateReadScope(
        original, "2026-09-09T00:00:00", "2026-09-26T00:00:00"))
    unknown = initial["metrics"]["machine_change_count"]
    summary = first_dashboard["machine_changes"]
    entry = next(row for row in first_dashboard["tradeoffs"]["all_differences"] if row["metric_key"] == "machine_change_count")
    assert (summary["count"], summary["known_count"], summary["unknown_count"]) == (None, 0, unknown["total_count"])
    assert summary["unknown_count"] == unknown["unknown_count"] == 2
    assert entry["state"] == unknown["state"] == "unavailable"
    assert entry["reason"] == unknown["reason"] == baseline_reason("no_admission_baseline")
    assert entry["reference_value"] is entry["selected_value"] is None
    # 没有正式计划就没有两份安排都已排齐工序的批次：值班台与推荐两条比较链的交付差值读共同结果里同一个原因，
    # 正文已是“指标名：原因”。
    empty = {"code": "common_completed_set_empty", "message": "没有两份安排都已排齐工序的批次。"}
    client, _ = api(case)
    recommended = decision_summary(client, first_run, comparison_mode="admission_official",
                                   selected_candidate_ref=original)["data"]["recommendation"]["current_comparison"]
    for differences in (first_dashboard["tradeoffs"]["all_differences"], recommended["all_differences"]):
        delivery = [row for row in differences if row["scope"] == "common_completed_batches"]
        assert [row["metric_key"] for row in delivery] == ["overdue_count", "total_tardiness_hours"]
        for row in delivery:
            assert (row["state"], row["value"], row["direction"], row["reason"]) == ("unavailable", None, "neutral", empty)
            assert row["text"] == row["label"] + "：" + empty["message"] and row["compared_batch_count"] == 0
    adopter = service(case.conn)
    preview = adopter.preview(original)
    adopter.adopt(original, preview["write_context"]["write_token"], "shared-formal-adoption", INTENT)
    accepted = case.accept(key="shared-formal-run-selected", settings=case.settings("B1"))
    selected_run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert selected_run["state"] == "complete"
    selected_ref = selected_run["candidates"][0]["candidate_ref"]
    changes = detail(client, accepted["run_ref"], "changeovers", selected_candidate_ref=selected_ref,
        comparison_mode="admission_official", range_start="2026-09-09T00:00:00", range_end="2026-09-26T00:00:00")["data"]
    for side, value in (("before", 1), ("after", 0)):
        metric = changes["summary"][side]["type_changeover_count"]
        assert metric["value"] == value and metric["total_count"] == 1
    difference = changes["summary"]["deltas"]["type_changeover_count"]
    assert difference["reference_value"] == 1 and difference["selected_value"] == 0
    assert difference["value"] == -1 and difference["state"] == "comparable" and difference["direction"] == "better"
    assert len(changes["items"]) == 1
    predecessor = changes["items"][0]
    first_ref, second_ref = (operation_ref(case, key) for key in (case.op_id, second_id))
    assert predecessor["event_side"] == "reference"
    assert predecessor["previous_operation_ref"] == second_ref and predecessor["next_operation_ref"] == first_ref
    selected_dashboard, *_ = read_candidate_comparison(case.conn, RunCandidateReadScope(
        selected_ref, "2026-09-09T00:00:00", "2026-09-26T00:00:00"))
    entry = next(row for row in selected_dashboard["tradeoffs"]["all_differences"] if row["metric_key"] == "type_changeover_count")
    assert entry["reference_value"] == 1 and entry["selected_value"] == 0
    assert entry["value"] == -1 and entry["state"] == "comparable" and entry["direction"] == "better"
    # 候选把 B1 工序挪到比较窗之后：两侧同批工序相同，但窗内后序成员不同，看板差值保持中性，不误判改善。
    store = CandidateStore(case.conn)
    with store.snapshot():
        official = DecisionSource(
            store,
            accepted["run_ref"],
            admitted_query=admit_decision_query(
                comparison_mode="admission_official",
                selected_candidate_ref=selected_ref,
            ),
        )
        window_start = local_time(official.operation_arrangements("reference")[first_ref]["start"])
    window_end = window_start + timedelta(minutes=30)
    moved_start, moved_end = window_end + timedelta(hours=1), window_end + timedelta(hours=2)
    original_tasks = DecisionSource.analysis_tasks

    def moved_out_of_window(source, key):
        rows = original_tasks(source, key)
        name = source.computation_key(key)
        if name != selected_ref:
            return rows
        moved = [dict(row, start=moved_start.isoformat(), end=moved_end.isoformat()) if row["operation_ref"] == first_ref
                 else row for row in rows]
        source._task_intervals[name] = {row["row_ref"]: (local_time(row["start"]), local_time(row["end"])) for row in moved}
        return moved

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(DecisionSource, "analysis_tasks", moved_out_of_window)
        moved_dashboard, *_ = read_candidate_comparison(case.conn, RunCandidateReadScope(
            selected_ref, window_start.isoformat(), window_end.isoformat()))
    summary = moved_dashboard["summary"]
    assert (summary["before"]["changeovers"]["value"], summary["after"]["changeovers"]["value"]) == (1, 0)
    entry = next(row for row in moved_dashboard["tradeoffs"]["all_differences"] if row["metric_key"] == "type_changeover_count")
    assert (entry["state"], entry["direction"], entry["value"]) == ("different_coverage", "neutral", None)
    # 第二次采用覆盖 B1、B2（每次采用都覆盖已有正式安排的完整工序范围）。
    _, second = run(case, "second-adoption")
    preview = adopter.preview(second)
    assert preview["validation"]["can_adopt"], preview
    adopter.adopt(second, preview["write_context"]["write_token"], "shared-formal-adoption-2", INTENT)
    run_ref, candidate = run(case, "comparison")
    source = read_candidate_source(CandidateStore(case.conn), candidate)
    captured = deepcopy(source.capture)
    baseline_view, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(RunCandidateBaselineScope(candidate), bind_snapshot=lambda scope, state: state)
    assert baseline_view["baseline"]["captured_task_count"] == 2
    assert all(row["baseline_segment"] is not None for row in baseline_view["comparisons"])
    analysis, _ = read_candidate_analysis(case.conn, candidate, bind_snapshot=lambda scope, state: state)
    dashboard, *_ = read_candidate_comparison(case.conn, RunCandidateReadScope(
        candidate, "2026-09-09T00:00:00", "2026-09-26T00:00:00"))
    store = CandidateStore(case.conn)
    with store.snapshot():
        decision = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(
                comparison_mode="admission_official",
                selected_candidate_ref=candidate,
            ),
        )
        batches = decision_details(decision, "batches", normalize_filters("batches"))
    rows, summary = batches["items"], batches["summary"]
    expected = {row["batch_ref"]: row["before"] for row in rows}
    for data in (analysis, dashboard):
        assert {row["batch_ref"]: row["before"] for row in data["batches"]} == expected
        assert data["baseline"]["captured_task_count"] == 2
        assert data["baseline"]["version"] == baseline_view["baseline"]["version"] == 2
    assert all(row["schedule_complete"] and row["risk"] == "on_time" for row in expected.values())
    assert dashboard["summary"]["before"]["known_due_count"] == 2
    assert dashboard["summary"]["before"]["unknown_due_count"] == 0
    assert dashboard["summary"]["before"]["total_tardiness_hours"] == summary["before"]["total_tardiness_hours"] == 0
    assert dashboard["machine_changes"]["count"] == analysis["metrics"]["machine_change_count"]["value"] == 0
    # 有正式计划时已知工序数就是所选批次仍在计划的工序数，不会出现负数。
    assert dashboard["machine_changes"]["known_count"] == analysis["metrics"]["machine_change_count"]["total_count"] == 2
    assert dashboard["machine_changes"]["unknown_count"] == 0
    entry = next(row for row in dashboard["tradeoffs"]["all_differences"] if row["metric_key"] == "machine_change_count")
    assert (entry["state"], entry["reference_value"], entry["selected_value"], entry["value"]) == ("comparable", 0, 0, 0)
    assert read_candidate_source(CandidateStore(case.conn), candidate).capture == captured
