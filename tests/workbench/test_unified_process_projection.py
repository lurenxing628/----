"""The saved shared process v2 projects to the public process read model, and its export writes the same facts."""

import csv
import io
import json
import os
from contextlib import nullcontext
from copy import deepcopy
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_artifact import UNIFIED_PROCESS_VERSION
from core.models.workbench_terms import (
    OBJECTIVE_STATUS_LABELS,
    PROCESS_FLAG_LABELS,
    PROCESS_STOP_REASON_LABELS,
    SEARCH_DEPTH_TIER_LABELS,
    SEARCH_STAGE_LABELS,
)
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.decision_selection_explanation import objective_winner_reason_text
from core.services.workbench.facts.unified_process import PROCESS_CANDIDATE_FIELDS
from core.services.workbench.run.decision_process import (
    normalize_process_filters,
    process_details,
    process_export_records,
    resolve_process_filters,
)
from core.services.workbench.run.decision_process_export import process_csv, process_export_tables
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import BASE, api, compute
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.test_run_decision_api import decision
from tests.workbench.test_run_decision_impact_api import detail

FIXTURES = Path(__file__).parent / "fixtures"
SNAPSHOT = {"snapshot_ref": "s" * 32, "as_of": "2026-10-15T01:30:00"}
TABLES = ["共同计算", "目标预算", "进步事件", "搜索阶段", "评价范围", "范围成员"]


def _fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _golden(name, keys, value):
    """The fixture's public read model under the key path ``keys`` equals ``value`` as the browser receives it;
    ``APS_PROCESS_GOLDEN_WRITE=1`` rewrites it from the projection."""
    value = json.loads(json.dumps(value))
    fixture = _fixture(name)
    *parents, last = keys
    holder = fixture
    for key in parents:
        holder = holder[key]
    if os.environ.get("APS_PROCESS_GOLDEN_WRITE") == "1":
        holder[last] = value
        (FIXTURES / name).write_text(json.dumps(fixture, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert holder[last] == value


def _source(saved):
    """The decision source a process read uses: the run, its candidate catalog, the saved process and the view scope."""
    by_ref = {row["candidate_ref"]: row for row in saved["candidates"]}
    source = SimpleNamespace(run={"run_ref": saved["run_ref"]}, rows=[{"candidate_ref": ref} for ref in by_ref],
                             saved_process=saved["process"], selected_ref=saved["selected_candidate_ref"],
                             context={"run_options": saved["scope"]["run_options"]}, scope=saved["scope"],
                             baseline=saved["baseline"])
    source._candidate_reference = lambda ref: None if ref is None else by_ref[ref]
    source.saved_candidate_catalog = lambda ref, fields: {key: by_ref[ref][key] for key in fields}
    return source


def _details(source, *, page=1, size=20, **filters):
    return process_details(source, resolve_process_filters(source, normalize_process_filters(**filters)), page=page, size=size)


def _export(saved, *, include_all_objectives, **filters):
    source = _source(saved)
    resolved = resolve_process_filters(source, normalize_process_filters(**filters))
    data = {"run": {"run_ref": saved["run_ref"]}, "capture_ref": saved["run_ref"], "scope": saved["scope"],
            "baseline": saved["baseline"],
            "recommendation": {"candidate_ref": saved["selected_candidate_ref"],
                               "recommendation_version": "decision-recommendation-v1"},
            "export_process": process_export_records(source, resolved, include_all_objectives=include_all_objectives)}
    return data, process_export_tables(data, SNAPSHOT)


def _rows(tables, title):
    headers, rows = tables[title]
    return [dict(zip(headers, row)) for row in rows]


def _label(name):
    return OBJECTIVE_SPECS[name].process_label


def test_controlled_process_projects_decode_sequence_milestones_per_direction():
    fixture = _fixture("unified_process_controlled.json")
    saved = fixture["saved"]
    process, source = saved["process"], _source(saved)
    original = deepcopy(process)
    view = _details(source)
    assert set(view) == {"run_ref", "capture_ref", "scope", "baseline", "process_version", "stop_reason", "objectives",
                         "scopes", "candidate", "candidates", "summary", "budget", "selected_objective", "stages",
                         "progress", "items", "page", "filters"}
    assert (view["process_version"], view["stop_reason"]) == (UNIFIED_PROCESS_VERSION, "stagnated")
    assert view["summary"] == {"elapsed_ms": 812, "first_complete_seq": 146, "first_improvement_seq": 7,
                               "last_improvement_seq": 7}
    assert view["budget"] == {"search_depth_tier": "standard", "budget_decodes": 420, "consumed_decodes": 318,
                              "reused_decodes": 29, "objectives": {
                                  "min_overdue": {"objective_status": "searched", "allotted_decodes": 140,
                                                  "consumed_decodes": 120},
                                  "min_tardiness": {"objective_status": "paused_no_gain", "allotted_decodes": 140,
                                                    "consumed_decodes": 60},
                                  "min_changeover": {"objective_status": "searched", "allotted_decodes": 140,
                                                     "consumed_decodes": 138}}}
    # 前期部分排齐的评价范围评分已知，第 146 次首次排齐换到完整范围。
    assert view["scopes"] == {
        "1": {"objective_scope": "completed_batches_only", "components_known": True, "is_complete": False,
              "scheduled_operation_count": 2, "complete_batch_count": 1},
        "2": {"objective_scope": "all_batches", "components_known": True, "is_complete": True,
              "scheduled_operation_count": 3, "complete_batch_count": 3}}
    assert [row["name"] for row in view["objectives"]] == process["target_objectives"]
    assert view["candidates"] == [{key: row[key] for key in PROCESS_CANDIDATE_FIELDS} for row in saved["candidates"]]
    assert view["candidate"] == view["candidates"][0]
    assert view["filters"] == {"section": "process", "process_candidate_ref": saved["selected_candidate_ref"],
                               "objective": "min_overdue", "sort": "seq", "order": "asc"}
    assert view["stages"] == process["targets"]["min_overdue"]["stages"]
    assert view["progress"]["event_total_count"] == 4
    assert view["progress"]["winner_reason_code"] is view["progress"]["winner_reason_text"] is None
    assert view["items"] == view["progress"]["points"]
    assert view["page"] == {"number": 1, "size": 20, "total": 4, "pages": 1, "has_more": False}

    # Each direction keeps its own field order, so the primary value is the field after the unscheduled count. A run
    # knows the score components on every scope, and a direction with a winner ends with its final point.
    primary_values = {"min_overdue": [1, 0, 1, 1], "min_tardiness": [4.0, 0.0, 10.0, 10.0],
                      "min_changeover": [3, 2, 7, 5, 5]}
    improvements = {"min_overdue": (7, 7), "min_tardiness": (7, 7), "min_changeover": (7, 205)}
    for objective, values in primary_values.items():
        target, projected = process["targets"][objective], _details(source, objective=objective)
        points = projected["progress"]["points"]
        assert [point["primary_value"] for point in points] == values
        assert [{key: value for key, value in point.items() if key != "primary_value"} for point in points] == target["points"]
        assert points[-1]["flags"] == ["final"] and projected["progress"]["winner_reason_code"] is None
        assert [field["key"] for field in projected["selected_objective"]["score_fields"]] == target["field_order"]
        assert projected["selected_objective"]["primary_metric_key"] == target["field_order"][1]
        assert (projected["summary"]["first_improvement_seq"], projected["summary"]["last_improvement_seq"]) == improvements[objective]
        assert projected["summary"]["elapsed_ms"] == 812 and projected["budget"] == view["budget"]
        assert projected["stages"] == target["stages"] and projected["progress"]["event_total_count"] == target["event_total_count"]
    changeover = _details(source, objective="min_changeover")["selected_objective"]
    assert changeover["unit"] == "次" and _details(source, objective="min_tardiness")["selected_objective"]["unit"] == "小时"
    assert [(field["key"], field["label"], field["unit"]) for field in changeover["score_fields"]] == [
        ("failed_ops", "未安排工序", "道"), ("changeover_count", "算法工种切换", "次"), ("overdue_count", "算法超期批次", "批次"),
        ("total_tardiness_hours", "算法总拖期", "小时"), ("weighted_tardiness_hours", "算法加权拖期", "小时"),
        ("makespan_hours", "已排跨度", "小时")]

    # The viewed candidate's first-found decode is a saved point of the direction it was found in; a direction where that
    # decode changed nothing has no point at that sequence.
    first, second = saved["candidates"]
    for candidate, flags in ((first, [["first_complete"]]), (second, [["strict_improvement"]])):
        anchored = _details(source, process_candidate_ref=candidate["candidate_ref"],
                            objective=candidate["origin"]["search_objective"])
        found = [point for point in anchored["progress"]["points"] if point["seq"] == anchored["candidate"]["first_found_seq"]]
        assert [point["flags"] for point in found] == flags
    elsewhere = _details(source, process_candidate_ref=second["candidate_ref"], objective="min_overdue")
    assert elsewhere["progress"]["points"] and all(
        point["seq"] != second["first_found_seq"] for point in elsewhere["progress"]["points"])

    # Points sort by decode sequence or by primary value; equal primary values keep the saved order.
    def seqs(**filters):
        return [point["seq"] for point in _details(source, **filters)["items"]]
    assert seqs(order="desc") == [318, 146, 7, 1]
    assert seqs(sort="primary_value") == [7, 1, 146, 318]
    assert seqs(sort="primary_value", order="desc") == [1, 146, 318, 7]
    first_page, last_page = _details(source, size=2), _details(source, size=2, page=2)
    assert [point["seq"] for point in first_page["items"]] == [1, 7]
    assert [point["seq"] for point in last_page["items"]] == [146, 318]
    assert first_page["page"] == {"number": 1, "size": 2, "total": 4, "pages": 2, "has_more": True}
    assert last_page["page"] == {"number": 2, "size": 2, "total": 4, "pages": 2, "has_more": False}
    assert first_page["progress"] == last_page["progress"] == view["progress"]
    for read in (lambda: normalize_process_filters(sort="elapsed_ms"), lambda: normalize_process_filters(sort="event_index"),
                 lambda: normalize_process_filters(order="up"),
                 lambda: resolve_process_filters(source, normalize_process_filters(objective="min_weighted_tardiness"))):
        with pytest.raises(WorkbenchCommandRejected) as caught:
            read()
        assert (caught.value.code, caught.value.status) == ("invalid_input", 422)
    assert process == original
    _golden("unified_process_controlled.json", ("improvement",), view)
    _golden("unified_process_controlled.json", ("improvement_changeover",),
            _details(source, process_candidate_ref=second["candidate_ref"], objective="min_changeover"))


def test_controlled_runs_without_winner_state_the_saved_reason_and_save_no_final_point():
    """缺料运行各评价范围的评分分量都不可用；两张策略卡排齐的工序集合不同时部分范围不可比。两类运行各方向都没有赢家，
    投影给出保存的原因与中文说明，过程点里没有最终点。"""
    cases = _fixture("unified_process_controlled.json")["unavailable"]
    assert list(cases) == ["score_components_unavailable", "partial_scopes_incomparable"]
    for code, case in cases.items():
        saved = case["saved"]
        source = _source(saved)
        original = deepcopy(saved["process"])
        for objective in saved["process"]["target_objectives"]:
            projected = _details(source, objective=objective)
            progress = projected["progress"]
            assert (progress["winner_reason_code"], progress["winner_reason_text"]) == (code, objective_winner_reason_text(code))
            assert progress["points"] and not any("final" in point["flags"] for point in progress["points"])
            known = [point["primary_value"] is not None for point in progress["points"]]
            assert known == [code == "partial_scopes_incomparable"] * len(known)
            assert projected["summary"]["first_complete_seq"] is None
        assert saved["process"] == original
        _golden("unified_process_controlled.json", ("unavailable", code, "view"), _details(source))
    # 缺料运行分量未知的点只存未安排工序数；不可比运行推荐的 B 卡首次发现于一次没改变在任最优的排法计算，过程里没有这一点。
    missing = _details(_source(cases["score_components_unavailable"]["saved"]))
    assert [point["score"] for point in missing["progress"]["points"]] == [[1], [0]]
    assert not any(point["flags"] for point in missing["progress"]["points"])
    incomparable = _details(_source(cases["partial_scopes_incomparable"]["saved"]))
    assert incomparable["candidate"]["strategy_role"] == "rush_minimal_shift"
    assert all(point["seq"] != incomparable["candidate"]["first_found_seq"] for point in incomparable["progress"]["points"])


def test_controlled_process_export_writes_six_tables_by_decode_sequence():
    saved = _fixture("unified_process_controlled.json")["saved"]
    process, (first, second) = saved["process"], saved["candidates"]
    original = deepcopy(process)
    data, tables = _export(saved, include_all_objectives=True)
    assert list(tables) == TABLES
    summary, = _rows(tables, "共同计算")
    for label, value in (("record_kind", "run_process_summary"), ("过程版本", UNIFIED_PROCESS_VERSION),
                         ("共同总耗时（毫秒）", 812), ("停止原因", PROCESS_STOP_REASON_LABELS["stagnated"]),
                         ("主目标", _label("min_overdue")),
                         ("目标方向目录", "、".join(_label(name) for name in process["target_objectives"])),
                         ("搜索深度", SEARCH_DEPTH_TIER_LABELS["standard"]), ("排法计算预算次数", 420),
                         ("已用排法计算次数", 318), ("复用排法计算次数", 29), ("首个完整解序号", 146),
                         ("查看过程候选编号", first["candidate_ref"]), ("查看过程候选名称", first["label"]),
                         ("查看过程候选首次发现序号", 146), ("保存推荐候选编号", first["candidate_ref"]),
                         ("查看基准编号", first["candidate_ref"])):
        assert summary[label] == value, label
    assert summary["共同候选来源目录"] == (
        "候选编号：" + first["candidate_ref"] + " · 候选名称：交期优先 · 拖期更轻 · 状态：计算完成"
        " · 代表方向：" + _label("min_overdue") + "、" + _label("min_tardiness") + " · 首次发现序号：146"
        " · 来源方向：" + _label("min_overdue") + " · 来源阶段：" + SEARCH_STAGE_LABELS["repair"] + " · 生成策略：优先级优先"
        " · 派工方式：智能派工 · 派工规则：综合判断更紧急的先做（交期视野 0.5）；"
        "候选编号：" + second["candidate_ref"] + " · 候选名称：切换更少 · 状态：计算完成"
        " · 代表方向：" + _label("min_changeover") + " · 首次发现序号：205 · 来源方向：" + _label("min_changeover")
        + " · 来源阶段：" + SEARCH_STAGE_LABELS["vns"] + " · 生成策略：交期优先 · 派工方式：按批次顺序排 · 派工规则：无")

    budgets = _rows(tables, "目标预算")
    assert [(row["优化方向"], row["方向状态"], row["方向分配排法计算次数"], row["方向已用排法计算次数"], row["首次评分改善序号"],
             row["最后评分改善序号"], row["进展事件总数"], row["方向无赢家原因码"], row["方向无赢家原因"]) for row in budgets] == [
        ("min_overdue", OBJECTIVE_STATUS_LABELS["searched"], 140, 120, 7, 7, 4, None, None),
        ("min_tardiness", OBJECTIVE_STATUS_LABELS["paused_no_gain"], 140, 60, 7, 7, 4, None, None),
        ("min_changeover", OBJECTIVE_STATUS_LABELS["searched"], 140, 138, 7, 205, 5, None, None)]

    points = _rows(tables, "进步事件")
    assert [(row["优化方向"], row["排法计算序号"]) for row in points] == [
        (name, point["seq"]) for name in process["target_objectives"] for point in process["targets"][name]["points"]]
    overdue = [row for row in points if row["优化方向"] == "min_overdue"]
    assert [row["业务主值"] for row in overdue] == [1, 0, 1, 1]
    assert [row["进步标记"] for row in overdue] == [PROCESS_FLAG_LABELS[flag] for flag in
                                                ("first_valid", "strict_improvement", "first_complete", "final")]
    assert [overdue[0]["评分分量" + str(index)] for index in range(6)] == [1, 1, 6.0, 4.0, 30.0, 3]
    assert [overdue[2]["评分分量" + str(index)] for index in range(6)] == [0, 1, 12.5, 10.0, 188.0, 7]
    assert [overdue[0]["评分分量" + str(index) + "指标key"] for index in range(6)] == process["targets"]["min_overdue"]["field_order"]
    assert [overdue[0]["评分分量" + str(index) + "单位"] for index in range(6)] == ["道", "批次", "小时", "小时", "小时", "次"]
    assert [(row["阶段"], row["实际搜索方向"], row["评价范围编号"]) for row in overdue[1:3]] == [
        (SEARCH_STAGE_LABELS["profiles"], _label("min_overdue"), "1"), (SEARCH_STAGE_LABELS["repair"], _label("min_overdue"), "2")]

    stages = _rows(tables, "搜索阶段")
    assert [(row["优化方向"], row["阶段"], row["阶段首个序号"], row["阶段末个序号"], row["阶段排法计算次数"],
             row["阶段评分改善次数"]) for row in stages] == [
        (name, SEARCH_STAGE_LABELS[stage["phase"]], stage["first_seq"], stage["last_seq"], stage["decodes"],
         stage["improvements"]) for name in process["target_objectives"] for stage in process["targets"][name]["stages"]]
    assert len(stages) == 5
    assert [(row["评价范围编号"], row["已排工序成员数"], row["排齐批次成员数"]) for row in _rows(tables, "评价范围")] == [
        ("1", 2, 1), ("2", 3, 3)]
    members = _rows(tables, "范围成员")
    assert [row["成员永久编号"] for row in members if row["评价范围编号"] == "2" and row["成员类型"] == "已安排工序"] == \
        process["scopes"]["2"]["scheduled_operation_refs"]
    assert len(members) == 9

    # The CSV is the six tables laid end to end under one header row.
    headers, flat = process_csv(data, SNAPSHOT)
    flat = [dict(zip(headers, row)) for row in flat]
    assert len(flat) == sum(len(table[1]) for table in tables.values()) == 1 + 3 + 13 + 5 + 2 + 9
    items = iter(flat)
    for title in TABLES:
        for row in _rows(tables, title):
            item = next(items)
            assert all(item[key] == value for key, value in row.items())

    # One direction's export writes its own rows in the chosen order; the full export adds the others in decode order.
    _, single = _export(saved, include_all_objectives=False, objective="min_tardiness", order="desc")
    assert [row["优化方向"] for row in _rows(single, "目标预算")] == ["min_tardiness"]
    assert [row["排法计算序号"] for row in _rows(single, "进步事件")] == [318, 146, 7, 1]
    assert len(_rows(single, "共同计算")) == 1 and len(_rows(single, "范围成员")) == len(members)
    _, ranked = _export(saved, include_all_objectives=True, objective="min_tardiness", sort="primary_value",
                        process_candidate_ref=second["candidate_ref"])
    ranked_points = _rows(ranked, "进步事件")
    assert [row["排法计算序号"] for row in ranked_points if row["优化方向"] == "min_tardiness"] == [7, 1, 146, 318]
    assert [row["排法计算序号"] for row in ranked_points if row["优化方向"] == "min_overdue"] == [1, 7, 146, 318]
    assert _rows(ranked, "共同计算")[0]["查看过程候选首次发现序号"] == 205
    assert process == original


def test_greedy_http_process_projects_each_direction_from_one_construction():
    fixture = _fixture("unified_process_http.json")
    saved = fixture["saved"]
    source = _source(saved)
    assert fixture["decision_summary"]["run"]["run_ref"] == saved["run_ref"]
    assert [(row["candidate_ref"], row["first_found_seq"]) for row in fixture["decision_summary"]["candidates"]] == [
        (row["candidate_ref"], row["first_found_seq"]) for row in saved["candidates"]]
    views = {objective: _details(source, objective=objective) for objective in saved["process"]["target_objectives"]}
    statuses = {}
    for objective, view in views.items():
        assert view["stop_reason"] == "greedy_single_construction"
        assert view["summary"] == {"elapsed_ms": 50, "first_complete_seq": 1, "first_improvement_seq": None,
                                   "last_improvement_seq": None}
        assert [(point["seq"], point["flags"]) for point in view["progress"]["points"]] == [
            (1, ["first_valid", "first_complete"]), (1, ["final"])]
        assert view["progress"]["points"][0]["primary_value"] == 0 and view["candidate"]["first_found_seq"] == 1
        statuses[objective] = view["budget"]["objectives"][objective]["objective_status"]
    assert statuses == {"min_overdue": "searched", "min_tardiness": "not_applicable", "min_changeover": "not_applicable"}
    assert views["min_tardiness"]["stages"] == views["min_changeover"]["stages"] == []
    assert views["min_overdue"]["budget"]["budget_decodes"] == views["min_overdue"]["budget"]["consumed_decodes"] == 1
    _golden("unified_process_http.json", ("process_by_objective",), views)


def test_missing_material_strategy_cards_project_unavailable_scores_and_export_consistently(candidate_case):
    """真实缺料三卡运行：三方向均输出 score_components_unavailable、保留观察点、无伪 final、分量未知的点只存未安排工序数，
    API 与 CSV/XLSX 一致。待 B2 合并后实跑（依赖 Go 求解切流与 v2 保存过程）。"""
    case = candidate_case
    _, v1_refs = compute(case, case.settings("B1"))
    adopter = adoption_service(case.conn)
    checked = adopter.preview(v1_refs[0])
    assert checked["validation"]["can_adopt"] is True
    assert adopter.adopt(v1_refs[0], checked["write_context"]["write_token"], "missing-mat-adopt-v1", INTENT)["result"] == "committed"

    case.batch("B2", quantity=3, due_date="2026-09-12")
    op_b2 = case.operation("B2", seq=1, setup_us=0, unit_us=HOUR_US)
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
    executed = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert executed is not None
    run_ref, refs = executed["run_ref"], [row["candidate_ref"] for row in executed["candidates"]]
    raw = json.loads(case.conn.execute("SELECT process_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (run_ref,)).fetchone()[0])
    targets, code = raw["target_objectives"], "score_components_unavailable"
    expected_text = objective_winner_reason_text(code)

    client = api(case)
    query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[-1]}
    overview = decision(client, run_ref, **query)
    assert len(overview["data"]["candidates"]) == 3
    basis = overview["data"]["selection_basis"]
    assert basis["objective_winners"] == dict.fromkeys(targets, None)
    assert basis["objective_winner_reasons"] == dict.fromkeys(targets, code)
    assert raw["scopes"] and all(not s["components_known"] and not s["is_complete"] and s["objective_scope"] == "unknown" for s in raw["scopes"].values())

    export_path = BASE + "/runs/" + run_ref + "/decision/export"
    for objective in targets:
        resp = detail(client, run_ref, "process", **dict(query, objective=objective, size=50))
        progress = resp["data"]["progress"]
        assert (progress["winner_reason_code"], progress["winner_reason_text"]) == (code, expected_text)
        assert raw["targets"][objective]["winner_reason_code"] == code and len(progress["points"]) >= 1
        assert all("final" not in pt["flags"] and pt["primary_value"] is None and pt["score"] == [0] for pt in progress["points"])
        csv_resp = client.get(export_path, query_string=dict(query, objective=objective, snapshot_ref=resp["meta"]["snapshot_ref"], section="process", format="csv"))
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
