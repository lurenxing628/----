"""Shared saved facts keep objective units, origins and full scopes in one export."""

import csv
import io
import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import date, datetime
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.models.objective import best_score_schema
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.scheduler.run.optimizer.process_evidence import POINT_BUDGET, sample_elapsed_points
from core.services.scheduler.run.optimizer.shared_budget import SharedSearchBudget
from core.services.scheduler.run.optimizer.shared_process import UNIFIED_PROCESS_VERSION, build_shared_process
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.decision_selection_explanation import objective_winner_reason_text
from core.services.workbench.facts.unified_process import prepare_unified_process, project_unified_process
from core.services.workbench.run.decision_process import (
    normalize_process_filters,
    process_details,
    process_export_records,
    resolve_process_filters,
)
from core.services.workbench.run.decision_process_export import process_csv, process_export_tables
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.shared_schedule_archive import (
    _failure,
    _result,
    arrangement_search,
    observation_events,
    observe_arrangement,
    search_winner_event_ids,
)
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import BASE, api, compute
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.test_run_decision_api import decision
from tests.workbench.test_run_decision_impact_api import detail


def test_shared_process_projection_and_export_keep_actual_objectives_and_one_run():
    targets = ["min_overdue", "min_tardiness", "min_changeover"]
    reference = lambda value: format(value, "048x")
    run_ref, first_ref, viewer_ref = reference(900), reference(901), reference(902)
    full_operations = [reference(index) for index in range(1, 701)]
    scopes = {"1": {"scheduled_operation_refs": full_operations[:1], "complete_batch_refs": [reference(800)],
                    "objective_scope": "unknown", "components_known": False, "is_complete": False},
              "2": {"scheduled_operation_refs": full_operations, "complete_batch_refs": [reference(800), reference(801)],
                    "objective_scope": "all_batches", "components_known": True, "is_complete": True}}
    events = [{"event_id": index, "event_type": "archive_observation", "elapsed_ms": elapsed,
               "search_objective": "min_overdue", "phase": phase, "verified": verified,
               "entry_id": index, "scope_ref": scope_ref, "origin": "multi_start"}
              for index, elapsed, phase, verified, scope_ref in (
                  (1, 10, "multi_start", False, "2"), (2, 20, "multi_start", True, "1"),
                  (3, 35, "local_search", True, "2"))]
    actions = [{"action_id": index, "search_objective": objective, "phase": phase,
                "initial_construction": initial, "started_elapsed_ms": start, "finished_elapsed_ms": end,
                "elapsed_ms": end - start, "evaluation_count": evaluations, "verified_evaluation_count": verified,
                "new_decisions": decisions, "reused_decisions": reuses, "skip_reason": reason,
                "improved_objectives": targets if index == 2 else []}
               for index, objective, phase, initial, start, end, evaluations, verified, decisions, reuses, reason in (
                   (1, "min_overdue", "multi_start", True, 0, 25, 2, 1, 2, 0, None),
                   (2, "min_overdue", "local_search", False, 25, 100, 1, 1, 1, 1, None),
                   (3, "min_changeover", "local_search", False, 100, 100, 0, 0, 0, 0, "time_budget"))]
    goal_budgets = {name: {"objective_status": "searched" if name == "min_overdue" else "not_searched_budget",
        "weight": 0.6 if name == "min_overdue" else 0.2, "elapsed_seconds": 0.1 if name == "min_overdue" else 0,
        "charged_seconds": 0.11 if name == "min_overdue" else 0, "preparation_seconds": 0.01 if name == "min_overdue" else 0,
        "action_count": sum(action["search_objective"] == name for action in actions),
        "new_decisions": sum(action["new_decisions"] for action in actions if action["search_objective"] == name),
        "reused_decisions": sum(action["reused_decisions"] for action in actions if action["search_objective"] == name),
        "probe_decisions": 1 if name == "min_overdue" else 0, "minimum_opportunity": name == "min_overdue",
        "improvement_action_count": 1 if name == "min_overdue" else 0, "has_gain": name == "min_overdue",
        "feedback_rate": 1 if name == "min_overdue" else 0, "feedback_bonus": 0, "unavailable_reason": None,
        "budget_reason": None if name == "min_overdue" else "time_budget",
        "phase_elapsed_seconds": {"prepare_view": 0.01, "multi_start": 0.025, "local_search": 0.075} if name == "min_overdue"
                                  else {"local_search": 0} if name == "min_changeover" else {}}
        for name in targets}
    metric_values = {"failed_ops": 0, "overdue_count": 2, "total_tardiness_hours": 5.5,
                     "weighted_tardiness_hours": 7.75, "makespan_hours": 3, "changeover_count": 4}
    trajectories = {}
    for name in targets:
        order = [field["key"] for field in best_score_schema(name)]
        points = [{"elapsed_ms": elapsed, "entry_id": entry_id, "source_event_id": entry_id,
                   "search_objective": "min_overdue", "origin": "multi_start", "field_order": order,
                   "score": [699] + [None] * (len(order) - 1) if scope_ref == "1" else [metric_values[key] for key in order],
                   "scope_ref": scope_ref, "segment": segment, "flags": flags}
                  for elapsed, entry_id, scope_ref, segment, flags in (
                      (20, 2, "1", 0, []), (35, 3, "2", 1, ["first_valid", "first_expected_complete"]),
                      (100, 3, "2", 1, ["final"]))]
        trajectories[name] = {**goal_budgets[name], "archive_improvement_count": 1, "best_entry_id": 3,
            "first_improvement_elapsed_ms": 35, "last_improvement_elapsed_ms": 35,
            "points": points, "sampling": {"policy": "elapsed_bucket_min", "point_budget": 200,
                "event_total_count": 3, "retained_point_count": 3, "bucket_count": 1, "bucket_width_ms": 0.5,
                "mandatory": ["first_valid", "first_expected_complete", "final"]}}
    bridge = {"search_objective": "min_overdue", "phase": "iterated_greedy", "before_entry_id": 2,
        "after_entry_id": 3, "elapsed_ms": 2.5, "started_elapsed_ms": 33, "finished_elapsed_ms": 35,
        "same_arrangement": False, "decoder_executed": True, "reference_kind": "parent_order", "source_event_id": 4}
    events.append({**bridge, "event_id": 4, "event_type": "reference_capture", "elapsed_ms": 35, "verified": False})
    # The run budget as the shared budget writes it; this fixture's per-direction ledger replaces its own.
    budget = SharedSearchBudget(clock=lambda: 0.1, started_at=0.0, deadline=10.0, target_objectives=tuple(targets),
                                configured_seconds=10).summary()
    process = {"version": UNIFIED_PROCESS_VERSION, "clock": "shared_monotonic", "elapsed_ms": 100,
        "stop_reason": "time_budget", "primary_objective": "min_overdue", "target_objectives": targets,
        "counts": {"actual_decoder_calls": 3, "new_decisions": 3, "decision_reuses": 1, "skipped_requests": 1,
                   "failed_decoder_calls": 0, "request_count": 4, "execution_counts": {"new_decision": 2, "trial_decode": 1}},
        "budget": {**budget, "objectives": goal_budgets},
        "events": events, "actions": actions, "bridges": [bridge], "targets": trajectories, "scopes": scopes}
    origins = ({"search_objective": "min_overdue", "phase": "multi_start", "origin": "multi_start", "dispatch_mode": "sgs",
                "dispatch_rule": "slack", "strategy": "priority_first", "repair_decision": None, "request_id": 1,
                "source_event_ref": 2, "execution_kind": "new_decision"},
               {"search_objective": "min_changeover", "phase": "elite_repair", "origin": "graph_ready_v2_repaired",
                "dispatch_mode": "sgs", "dispatch_rule": "atc:k=0.5", "strategy": "due_date_first",
                "repair_decision": {"batch_order": ["B2", "B1"], "operation_order": [5, 3], "resource_overrides": [[5, "M1", "O1"]]},
                "request_id": 2, "source_event_ref": 3, "execution_kind": "trial_decode",
                "graph_ready_profile": {"schema_version": 1, "candidate_origin": "graph_ready_v2_repaired",
                                        "weight_profile_slug": "v2_repair_operation", "candidate_policy": "elite_repair",
                                        "max_weight_profiles": 5}})
    candidates = [{"candidate_ref": ref, "label": label, "status": "completed", "representative_objectives": goals,
                   "origin": origin, "first_found_elapsed_ms": 35,
                   "search_evidence_ref": {"run_ref": run_ref, "source_event_id": 3}}
                  for ref, label, goals, origin in ((first_ref, "交期优先", targets[:2], origins[0]),
                                                    (viewer_ref, "切换更少", targets[2:], origins[1]))]
    original = deepcopy(process)
    projected = project_unified_process(process, objective="min_overdue", candidate=candidates[1], candidates=candidates)
    assert projected["summary"] == {"elapsed_ms": 100, "first_complete_elapsed_ms": 35,
                                    "first_improvement_elapsed_ms": 35, "last_improvement_elapsed_ms": 35}
    assert projected["selected_objective"]["name"] == "min_overdue"
    assert projected["candidate"]["candidate_ref"] == viewer_ref and projected["source_event"] == events[2]
    assert projected["counts"] == process["counts"] and projected["budget"] == process["budget"]
    expected_scopes = {
        key: {
            "scheduled_operation_count": len(value["scheduled_operation_refs"]),
            "complete_batch_count": len(value["complete_batch_refs"]),
            "objective_scope": value["objective_scope"],
            "components_known": value["components_known"],
            "is_complete": value["is_complete"],
        }
        for key, value in scopes.items()
    }
    assert projected["scopes"] == expected_scopes and "score_scope" not in projected["progress"]["points"][0]
    assert [point["primary_value"] for point in projected["progress"]["points"]] == [None, 2, 2]
    assert [point["segment"] for point in projected["progress"]["points"]] == [0, 1, 1]
    assert projected["progress"]["sampling"] == trajectories["min_overdue"]["sampling"]
    assert projected["actions"] == actions[:2]
    stages = {row["phase"]: row for row in projected["stages"]}
    assert stages["prepare_view"]["start_elapsed_ms"] is None and stages["prepare_view"]["elapsed_ms"] == 10
    assert stages["local_search"]["evaluation_count"] == stages["local_search"]["verified_evaluation_count"] == 1
    assert stages["local_search"]["elapsed_ms"] == 75 and stages["local_search"]["reused_decisions"] == 1
    tardiness = project_unified_process(process, objective="min_tardiness", candidate=candidates[1], candidates=candidates)
    changeover = project_unified_process(process, objective="min_changeover", candidate=candidates[1], candidates=candidates)
    assert tardiness["selected_objective"]["unit"] == "小时" and tardiness["progress"]["points"][-1]["primary_value"] == 5.5
    assert changeover["selected_objective"]["unit"] == "次" and changeover["progress"]["points"][-1]["primary_value"] == 4
    assert [(field["key"], field["label"], field["unit"]) for field in changeover["selected_objective"]["score_fields"]] == [
        ("failed_ops", "未安排工序", "道"), ("changeover_count", "算法工种切换", "次"), ("overdue_count", "算法超期批次", "批次"),
        ("total_tardiness_hours", "算法总拖期", "小时"), ("weighted_tardiness_hours", "算法加权拖期", "小时"), ("makespan_hours", "已排跨度", "小时")]
    assert tardiness["actions"] == [] and tardiness["budget"]["objectives"]["min_tardiness"]["objective_status"] == "not_searched_budget"
    for direction in (projected, tardiness, changeover):
        assert direction["summary"]["first_improvement_elapsed_ms"] == direction["summary"]["last_improvement_elapsed_ms"] == 35

    run_options = {"primary_objective": "min_overdue", "target_objectives": targets}
    source = SimpleNamespace(run={"run_ref": run_ref}, rows=[{"candidate_ref": row["candidate_ref"]} for row in candidates],
        saved_process=process, selected_ref=first_ref, context={"run_options": run_options},
        scope={"selected_candidate_ref": first_ref, "reference": {"candidate_ref": viewer_ref}, "run_options": run_options},
        baseline={"candidate_ref": viewer_ref}, basis={"strategy_cards": None, "objective_winner_reasons": {}})
    source._candidate_reference = lambda ref: None if ref is None else next(row for row in candidates if row["candidate_ref"] == ref)
    source.saved_candidate_catalog = lambda ref, fields=None: {key: value for key, value in next(
        row for row in candidates if row["candidate_ref"] == ref).items() if fields is None or key in fields}
    initial_scope = deepcopy(source.scope)
    first_page = process_details(source, resolve_process_filters(source, normalize_process_filters(process_candidate_ref=viewer_ref)), size=20, page=1)
    details = process_details(source, resolve_process_filters(source, normalize_process_filters(process_candidate_ref=viewer_ref)), size=20, page=2)
    assert details["candidate"]["candidate_ref"] == viewer_ref and details["source_event"] == events[2]
    assert details["selected_objective"]["name"] == details["filters"]["objective"] == "min_overdue"
    assert "actions" not in first_page and "actions" not in details
    assert first_page["items"] == actions[:2] and all("rank" not in action and "primary_value" not in action for action in first_page["items"])
    assert details["items"] == [] and details["page"] == {"number": 2, "size": 20, "total": 2, "pages": 1, "has_more": False}
    progress = process_details(source, resolve_process_filters(source, normalize_process_filters(
        objective="min_tardiness", record_kind="progress", sort="primary_value", order="desc")), size=20)
    assert progress["selected_objective"]["unit"] == "小时" and progress["items"][0]["primary_value"] == 5.5
    assert "actions" not in progress and progress["page"]["total"] == 3
    assert source.scope == initial_scope and progress["scope"] == details["scope"]
    for read in (lambda: resolve_process_filters(source, normalize_process_filters(objective="min_weighted_tardiness")),
                 lambda: normalize_process_filters(record_kind="attempts", sort="primary_value")):
        with pytest.raises(WorkbenchCommandRejected) as caught:
            read()
        assert caught.value.code == "invalid_input" and caught.value.status == 422
    exports = process_export_records(source, resolve_process_filters(source, normalize_process_filters()), include_all_objectives=True)
    assert exports["process"] is process and exports["export_objectives"] == targets
    reversed_exports = process_export_records(source, resolve_process_filters(source, normalize_process_filters(record_kind="progress", order="desc")),
                                              include_all_objectives=False)
    assert [row["elapsed_ms"] for row in reversed_exports["projected"]["progress"]["points"]] == [100, 35, 20]
    assert [row["action_id"] for row in reversed_exports["projected"]["actions"]] == [2, 1]
    filtered_filters = resolve_process_filters(source, normalize_process_filters(process_candidate_ref=viewer_ref, objective="min_tardiness",
        record_kind="progress", sort="elapsed_ms", order="desc"))
    filtered_exports = process_export_records(source, filtered_filters, include_all_objectives=False)
    assert filtered_exports["export_objectives"] == ["min_tardiness"]
    all_filtered_exports = process_export_records(source, filtered_filters, include_all_objectives=True)
    assert all_filtered_exports["export_objectives"] == targets
    assert all_filtered_exports["projected"] == filtered_exports["projected"]
    assert all_filtered_exports["projected"]["candidate"]["candidate_ref"] == viewer_ref
    assert all_filtered_exports["projected"]["selected_objective"]["name"] == "min_tardiness"
    assert all_filtered_exports["projected"]["scopes"] == expected_scopes and "items" not in all_filtered_exports["projected"] and source.scope == initial_scope
    many_actions = [{**actions[0], "action_id": index, "started_elapsed_ms": index, "finished_elapsed_ms": index + 1, "elapsed_ms": 1}
                    for index in range(1, 26)] + [{**actions[2], "action_id": 26}]
    paged_process = {**process, "actions": many_actions,
                     "budget": {**process["budget"], "objectives": {**goal_budgets,
                                "min_overdue": {**goal_budgets["min_overdue"], "action_count": 25}}}}
    paged_source = SimpleNamespace(**{**source.__dict__, "saved_process": paged_process})
    paged_filters = resolve_process_filters(paged_source, normalize_process_filters(process_candidate_ref=viewer_ref))
    page_one = process_details(paged_source, paged_filters, page=1, size=20)
    page_two = process_details(paged_source, paged_filters, page=2, size=20)
    paged_export = process_export_records(paged_source, paged_filters, include_all_objectives=False)
    assert "actions" not in page_one and "actions" not in page_two
    assert [row["action_id"] for row in page_one["items"]] == list(range(1, 21))
    assert [row["action_id"] for row in page_two["items"]] == list(range(21, 26))
    assert page_one["page"] == {"number": 1, "size": 20, "total": 25, "pages": 2, "has_more": True}
    assert page_two["page"] == {"number": 2, "size": 20, "total": 25, "pages": 2, "has_more": False}
    assert [row["action_id"] for row in paged_export["projected"]["actions"]] == list(range(1, 26))

    data = {"run": {"run_ref": run_ref}, "capture_ref": run_ref,
        "scope": {"selected_candidate_ref": first_ref, "comparison_mode": "candidates", "range_start": None, "range_end": None,
                  "resource_view": "selected_batches"}, "baseline": {"kind": "candidate", "candidate_ref": viewer_ref},
        "recommendation": {"candidate_ref": first_ref, "recommendation_version": "decision-recommendation-v1"},
        "export_process": {"process": process, "shared": prepare_unified_process(process), "export_objectives": targets, "projected": projected}}
    snapshot = {"snapshot_ref": "s" * 32, "as_of": "2026-10-15T01:30:00"}
    tables = process_export_tables(data, snapshot)
    rows = lambda title: [dict(zip(tables[title][0], row)) for row in tables[title][1]]
    assert len(rows("共同计算")) == len(rows("真实桥接")) == 1
    assert rows("共同计算")[0]["共同跳过执行次数"] == process["counts"]["skipped_requests"]
    assert rows("共同计算")[0]["共同不同决策请求数"] == process["counts"]["request_count"]
    assert "共同跳过请求数" not in tables["共同计算"][0] and "共同决策请求数" not in tables["共同计算"][0]
    assert rows("共同计算")[0]["保存推荐候选编号"] == first_ref and rows("共同计算")[0]["查看基准编号"] == viewer_ref
    assert len(rows("目标预算")) == 3 and len(rows("评价范围")) == 2
    all_filtered_tables = process_export_tables({**data, "export_process": all_filtered_exports}, snapshot)
    all_filtered_rows = lambda title: [dict(zip(all_filtered_tables[title][0], row)) for row in all_filtered_tables[title][1]]
    assert [row["优化方向"] for row in all_filtered_rows("目标预算")] == targets
    assert len(all_filtered_rows("共同计算")) == 1
    assert all_filtered_rows("共同计算")[0]["查看过程候选编号"] == viewer_ref
    assert all_filtered_rows("共同计算")[0]["查看过程来源事件编号"] == events[2]["event_id"]
    assert [row["累计共同耗时（毫秒）"] for row in all_filtered_rows("进步事件")
            if row["优化方向"] == "min_tardiness"] == [100, 35, 20]
    assert len(all_filtered_tables["范围成员"][1]) == len(tables["范围成员"][1])
    for target in rows("目标预算"):
        assert target["首次真实评分改善（毫秒）"] == target["最后真实评分改善（毫秒）"] == 35
        assert target["方向无赢家原因码"] is None and target["方向无赢家原因"] is None
    # 普通无正式版首排（strategy_cards is None）保留档案代表 final 且不输出无赢家原因。
    assert first_page["progress"]["winner_reason_code"] is None and first_page["progress"]["winner_reason_text"] is None
    assert "final" in first_page["progress"]["points"][-1]["flags"]
    members = rows("范围成员")
    assert len(members) == sum(len(scope[key]) for scope in scopes.values() for key in ("scheduled_operation_refs", "complete_batch_refs"))
    assert [row["成员永久编号"] for row in members
            if row["评价范围编号"] == "2" and row["成员类型"] == "已安排工序"] == full_operations
    # 共同候选来源目录逐个候选写全：方向用计算过程页面的名字，派工规则带交期视野，修补决定与图档逐项列出，编号照原值。
    assert rows("共同计算")[0]["共同候选来源目录"] == (
        "候选编号：" + first_ref + " · 候选名称：交期优先 · 状态：计算完成 · 代表方向：最少超期、最少拖期小时 · 首次发现（毫秒）：35"
        " · 来源方向：最少超期 · 来源阶段：尝试不同排法 · 来源类型：尝试不同排法 · 生成策略：优先级优先 · 派工方式：智能派工"
        " · 派工规则：时间余量少的先做 · 修补决定：无 · 计算请求编号：1 · 计算事件编号：2 · 执行方式：新算一次"
        " · 证据排产编号：" + run_ref + " · 证据来源事件编号：3；"
        "候选编号：" + viewer_ref + " · 候选名称：切换更少 · 状态：计算完成 · 代表方向：最少算法工种切换次数 · 首次发现（毫秒）：35"
        " · 来源方向：最少算法工种切换次数 · 来源阶段：局部调整排法 · 来源类型：修整优化排法 · 生成策略：交期优先 · 派工方式：智能派工"
        " · 派工规则：综合判断更紧急的先做（交期视野 0.5） · 修补决定：批次顺序 B2、B1 / 工序顺序 5、3 / 资源改派 工序 5 设备 M1 人员 O1"
        " · 计算请求编号：2 · 计算事件编号：3 · 执行方式：尝试调整后重算 · 图档来源：修整优化排法 · 图档权重方案：v2_repair_operation"
        " · 图档生成方式：局部调整优选排法 · 图档格式版本：1 · 图档方案上限：5 · 证据排产编号：" + run_ref + " · 证据来源事件编号：3")
    assert rows("共同计算")[0]["共同执行类型计数"] == "新算一次：2 · 尝试调整后重算：1"
    assert "停止判断：无" in rows("共同计算")[0]["共同预算"] and "各类计算用时样本（秒）：按批次顺序整次计算 无" in rows("共同计算")[0]["共同预算"]
    assert [row["来源事件编号"] for row in rows("进步事件")[:3]] == [2, 3, 3]
    assert rows("真实桥接")[0]["桥接实际耗时（毫秒）"] == 2.5
    assert all("代表排名" not in row and "业务主值" not in row for row in rows("搜索动作"))
    headers, flat = process_csv(data, snapshot)
    flat = [dict(zip(headers, row)) for row in flat]
    assert sum(row["record_kind"] == "run_process_summary" for row in flat) == 1
    assert len(flat) == sum(len(table[1]) for table in tables.values())
    csv_rows = iter(flat)
    for title in tables:
        for row in rows(title):
            item = next(csv_rows)
            assert all(item[key] == value for key, value in row.items())
    last_changeover = next(row for row in flat if row["record_kind"] == "progress_point" and row["优化方向"] == "min_changeover" and row["累计共同耗时（毫秒）"] == 100)
    assert last_changeover["业务主值"] == 4 and last_changeover["评分分量1单位"] == "次" and last_changeover["评分分量1指标key"] == "changeover_count"
    data["export_process"]["export_objectives"] = ["min_tardiness"]
    filtered = process_export_tables(data, snapshot)
    assert len(filtered["目标预算"][1]) == 1 and len(filtered["共同计算"][1]) == 1 and len(filtered["范围成员"][1]) == len(members)
    assert process == original


    # Decoded arrangements and their metrics feed the collector; finding an initial best is not improvement.
    worse, better = [_result(1, 5), _result(2, 7), _result(3, 9)], [_result(1, 0), _result(3, 1), _result(2, 2)]
    worse_order, better_order = ("B1", "B2", "B3"), ("B3", "B2", "B1")
    shared = arrangement_search("min_overdue")
    shared.phase = "initial_construct"
    observe_arrangement(shared, "min_overdue", worse, order=worse_order, origin="real_arrangement", elapsed_ms=10)
    initial = build_shared_process(
        shared.ledger, runtime_ms=100, stop_reason="completed", decode_stats={}, budget_stats=process["budget"],
        winner_event_ids=search_winner_event_ids(shared),
    )
    observed = observation_events(shared)
    assert observed[0]["initialized_objectives"] == targets and observed[0]["improved_objectives"] == []
    for target in initial["targets"].values():
        assert target["first_improvement_elapsed_ms"] is target["last_improvement_elapsed_ms"] is None
        assert all("strict_improvement" not in point["flags"] for point in target["points"])
    shared.phase = "improve"
    observe_arrangement(shared, "min_overdue", better, order=better_order, origin="real_arrangement", elapsed_ms=15)
    observe_arrangement(shared, "min_overdue", better, order=better_order, origin="real_duplicate", elapsed_ms=20)
    observed = observation_events(shared)
    assert observed[1]["improved_objectives"] == targets
    assert observed[2]["content_reused"] and observed[2]["improved_objectives"] == []
    actual = build_shared_process(
        shared.ledger, runtime_ms=100, stop_reason="completed", decode_stats={}, budget_stats=process["budget"],
        winner_event_ids=search_winner_event_ids(shared),
    )
    for target in actual["targets"].values():
        assert target["first_improvement_elapsed_ms"] == target["last_improvement_elapsed_ms"] == 15
        assert [(point["elapsed_ms"], point["source_event_id"]) for point in target["points"]
                if "strict_improvement" in point["flags"]] == [(15, observed[1]["event_id"])]
        assert "strict_improvement" not in target["points"][0]["flags"]
        assert target["points"][-1]["elapsed_ms"] == 100 and target["points"][-1]["flags"] == ["final"]

    # Within POINT_BUDGET, all points (including 999ms strict_improvement and 1000ms final) are preserved.
    sampled = arrangement_search("min_overdue")
    observe_arrangement(sampled, "min_overdue", worse, order=worse_order, origin="real_arrangement", elapsed_ms=10)
    observe_arrangement(sampled, "min_overdue", better, order=better_order, origin="real_arrangement", elapsed_ms=999)
    sampled_process = build_shared_process(
        sampled.ledger, runtime_ms=1000, stop_reason="completed", decode_stats={}, budget_stats=process["budget"],
        winner_event_ids=search_winner_event_ids(sampled),
    )
    for target in sampled_process["targets"].values():
        assert target["first_improvement_elapsed_ms"] == target["last_improvement_elapsed_ms"] == 999
        assert target["sampling"]["event_total_count"] == 3 and target["sampling"]["retained_point_count"] == 3
        assert [point["elapsed_ms"] for point in target["points"]] == [10, 999, 1000]
        assert "strict_improvement" in target["points"][1]["flags"]
        assert target["points"][-1]["flags"] == ["final"]

    # Above POINT_BUDGET, sampler keeps mandatory milestones plus the last non-milestone point per bucket.
    over_points = [
        {"elapsed_ms": 0, "flags": ["first_valid"]},
        *({"elapsed_ms": i * 2, "flags": ["strict_improvement"] if i == 100 else []} for i in range(1, POINT_BUDGET + 25)),
        {"elapsed_ms": 1000, "flags": ["final"]},
    ]
    kept, meta = sample_elapsed_points(over_points, elapsed_ms=1000)
    assert meta["event_total_count"] == len(over_points)
    assert meta["bucket_count"] == POINT_BUDGET - 2
    assert meta["retained_point_count"] == len(kept) <= POINT_BUDGET
    assert len(kept) < len(over_points)
    assert kept[0]["flags"] == ["first_valid"] and kept[-1]["flags"] == ["final"]
    assert kept[1]["elapsed_ms"] > over_points[1]["elapsed_ms"]

    # Only strict changes within the same known partial scope count; a new scope initializes separately. (A decode
    # reports every operation it leaves out as a failure, so its scope is never unknown within a known run.)
    partial = arrangement_search("min_overdue")
    observe_arrangement(partial, "min_overdue", [_result(1, 5), _result(2, 7)], failures=(_failure(3),),
                        order=("B1", "B2", "B3"), origin="known_partial", elapsed_ms=10)
    observe_arrangement(partial, "min_overdue", [_result(1, 0), _result(2, 2)], failures=(_failure(3),),
                        order=("B2", "B1", "B3"), origin="known_partial", elapsed_ms=15)
    observe_arrangement(partial, "min_overdue", [_result(1, 0), _result(3, 1)], failures=(_failure(2),),
                        order=("B1", "B3", "B2"), origin="other_partial_scope", elapsed_ms=30)
    partial_observed = observation_events(partial)
    assert partial_observed[0]["partial_group_improved_objectives"] == []
    assert partial_observed[1]["improved_objectives"] == []
    assert partial_observed[1]["partial_group_improved_objectives"] == targets
    assert partial_observed[2]["partial_group_improved_objectives"] == []
    assert partial_observed[2]["score_scope"] != partial_observed[1]["score_scope"]
    partial_process = build_shared_process(
        partial.ledger, runtime_ms=100, stop_reason="completed", decode_stats={}, budget_stats=process["budget"],
        winner_event_ids=search_winner_event_ids(partial),
    )
    partial_events_by_id = {ev["event_id"]: ev for ev in partial_process["events"]}
    for target in partial_process["targets"].values():
        assert target["first_improvement_elapsed_ms"] == target["last_improvement_elapsed_ms"] == 15
        assert [point["elapsed_ms"] for point in target["points"] if "strict_improvement" in point["flags"]] == [15]
        assert target["points"][-1]["flags"] == ["final"]
        for point in target["points"]:
            source = partial_events_by_id[point["source_event_id"]]
            assert point["scope_ref"] == source["scope_ref"]
            if "final" not in point["flags"]:
                assert point["elapsed_ms"] == source["elapsed_ms"]

    # Explicit winner_event_ids drives the final point directly from the ledger's recorded event.
    overridden = build_shared_process(
        partial.ledger, runtime_ms=100, stop_reason="completed", decode_stats={}, budget_stats=process["budget"],
        winner_event_ids={name: partial_observed[0]["event_id"] for name in targets},
    )
    for target in overridden["targets"].values():
        assert target["points"][-1]["source_event_id"] == partial_observed[0]["event_id"]
        assert target["points"][-1]["flags"] == ["final"]

    # A restored archive entry refreshes its evidence_event_ids to the restoring event. The archive keeps one
    # payload here, so the better entry evicts the first and another decision reproducing it restores it.
    restored_search = arrangement_search("min_overdue")
    restored_archive = restored_search.archive
    restored_archive.retention_limit = 1
    first_id = observe_arrangement(restored_search, "min_overdue", worse, order=worse_order, origin="first_decode",
                                   elapsed_ms=10)["archive_ref"].entry_id
    assert restored_search.evidence_event_ids[first_id] == observation_events(restored_search)[0]["event_id"]
    better_id = observe_arrangement(restored_search, "min_overdue", better, order=better_order, origin="better_decode",
                                    elapsed_ms=20)["archive_ref"].entry_id
    for target in restored_archive.target_objectives:
        restored_archive.set_starting_entries(target, (better_id,))
        restored_archive.accept_exploration(target, better_id)
    assert first_id not in restored_archive
    with restored_archive.retention_scope():
        observe_arrangement(restored_search, "min_overdue", worse, order=("B2", "B3", "B1"), origin="restored_decode",
                            elapsed_ms=30)
        assert restored_search.events[-1]["restored"] is True
        assert restored_search.evidence_event_ids[first_id] == restored_search.events[-1]["event_id"]
        assert restored_archive.entry(first_id).evidence_origin["origin"] == "restored_decode"


def test_missing_material_strategy_cards_project_unavailable_scores_and_export_consistently(candidate_case):
    """真实缺料三卡运行：三方向均输出 score_components_unavailable、保留观察点、无伪 final、未知评分分量为 null，API 与 CSV/XLSX 一致。"""
    case = candidate_case
    _, v1_refs = compute(case, case.settings("B1"))
    adopter = adoption_service(case.conn)
    checked = adopter.preview(v1_refs[0])
    assert checked["validation"]["can_adopt"] is True
    assert adopter.adopt(v1_refs[0], checked["write_context"]["write_token"], "missing-mat-adopt-v1", INTENT)["result"] == "committed"

    case.batch("B2", quantity=3, due_date="2026-09-12")
    op_b2 = case.operation("B2", seq=1, setup_hours=0, unit_hours=1.0)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    op_b2_ref = case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_b2),)).fetchone()[0]
    with TransactionManager(case.conn).transaction():
        b2_ref = case.ref("batch", "B2")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=b2_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b2_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"), "required_quantity": 3,
                      "available_quantity": 0, "operation_ref": op_b2_ref, "arrivals": []}],
        }))

    accepted = case.accept(key="missing-mat-run-v2-key", settings=case.settings("B1", "B2", material_strategy="stage"))
    executed = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert executed is not None
    run_ref, refs = executed["run_ref"], [row["candidate_ref"] for row in executed["candidates"]]
    raw = json.loads(case.conn.execute("SELECT process_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (run_ref,)).fetchone()[0])
    targets, code = raw["target_objectives"], "score_components_unavailable"
    expected_text = objective_winner_reason_text(code)

    client, _ = api(case)
    query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[-1]}
    overview = decision(client, run_ref, **query)
    assert len(overview["data"]["candidates"]) == 3
    basis = overview["data"]["selection_basis"]
    assert basis["objective_winners"] == dict.fromkeys(targets, None)
    assert basis["objective_winner_reasons"] == dict.fromkeys(targets, code)
    assert raw["scopes"] and all(not s["components_known"] and not s["is_complete"] and s["objective_scope"] == "unknown" for s in raw["scopes"].values())

    export_path = BASE + "/runs/" + run_ref + "/decision/export"
    for objective in targets:
        resp = detail(client, run_ref, "process", **dict(query, objective=objective, record_kind="progress", size=50))
        progress = resp["data"]["progress"]
        assert (progress["winner_reason_code"], progress["winner_reason_text"]) == (code, expected_text)
        assert raw["targets"][objective]["best_entry_id"] is None and len(progress["points"]) >= 1
        assert all("final" not in pt["flags"] and pt["primary_value"] is None and pt["score"][0] == 0 and all(v is None for v in pt["score"][1:]) for pt in progress["points"])
        csv_resp = client.get(export_path, query_string=dict(query, objective=objective, record_kind="progress", snapshot_ref=resp["meta"]["snapshot_ref"], section="process", format="csv"))
        assert csv_resp.status_code == 200, csv_resp.get_json()
        csv_rows = list(csv.DictReader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))
        csv_budget, = [r for r in csv_rows if r["record_kind"] == "objective_budget"]
        assert (csv_budget["优化方向"], csv_budget["方向无赢家原因码"], csv_budget["方向无赢家原因"]) == (objective, code, expected_text)
        csv_points = [r for r in csv_rows if r["record_kind"] == "progress_point"]
        assert len(csv_points) == len(progress["points"])
        assert all(r["业务主值"] == "" and r["评分分量0"] == "0" and all(r[f"评分分量{i}"] == "" for i in range(1, 6)) and "最终" not in r["进步标记"] for r in csv_points)

    xlsx_resp = client.get(export_path, query_string=dict(query, snapshot_ref=overview["meta"]["snapshot_ref"], section="all", format="xlsx"))
    assert xlsx_resp.status_code == 200, xlsx_resp.get_json()
    book = load_workbook(io.BytesIO(xlsx_resp.data), read_only=True, data_only=False)
    try:
        sheet_rows = lambda name: (lambda it, h: [dict(zip(h, c)) for c in it])(book[name].iter_rows(min_row=2), [c.value for c in next(book[name].iter_rows(max_row=1))])
        b_rows, p_rows = sheet_rows("目标预算"), sheet_rows("进步事件")
        assert [r["优化方向"].value for r in b_rows] == targets
        for row in b_rows:
            for col, val in (("方向无赢家原因码", code), ("方向无赢家原因", expected_text)):
                assert (row[col].value, row[col].data_type, row[col].number_format) == (val, "s", "@")
        assert len(p_rows) == sum(len(raw["targets"][obj]["points"]) for obj in targets)
        assert all(r["业务主值"].value is None and r["评分分量0"].value == 0 and all(r[f"评分分量{i}"].value is None for i in range(1, 6)) and "最终" not in str(r["进步标记"].value) for r in p_rows)
    finally:
        book.close()
