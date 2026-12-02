"""Saved recommendation evidence and its complete business export stay aligned."""

import csv
import io
import json
from contextlib import nullcontext
from copy import deepcopy

from openpyxl import load_workbook

from core.models.workbench_terms import (
    ADMISSION_STATUS_LABELS,
    BASELINE_KIND_LABELS,
    COMPARISON_MODE_LABELS,
    DECISION_DIRECTION_LABELS,
    DELIVERY_COMPLETION_STATE_LABELS,
    DUE_STATE_LABELS,
    EFFORT_EVIDENCE_SOURCE_LABELS,
    METRIC_SCOPE_LABELS,
    METRIC_SOURCE_LABELS,
    PREPARATION_ALLOCATION_LABELS,
    RECOMMENDATION_STATE_LABELS,
    RESOURCE_VIEW_LABELS,
)
from core.services.workbench.facts.decision_metrics import metric_definitions, metric_delta, metric_value
from core.services.workbench.facts.decision_selection_explanation import selection_explanation
from core.services.workbench.run.decision_recommendation import RecommendationSupport
from core.services.workbench.run.decision_recommendation_export import (
    COMPLETION_HEADERS,
    RECOMMENDATION_CSV_HEADERS,
    RECOMMENDATION_HEADERS,
    REMAINING_HEADERS,
    _explanations,
)
from core.services.workbench.run.decision_tradeoffs import aggregate_tradeoffs, tradeoff_entry
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.run_candidate_support import BASE, api, compute
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import operation_ref
from tests.workbench.test_run_decision_api import _assert_summary_matches_full, decision, decision_summary
from tests.workbench.test_run_decision_impact_api import detail


def test_tradeoffs_prioritize_business_groups_and_keep_all_differences_and_neutral_work():
    definitions = metric_definitions()
    values = {
        "unplanned_operation_count": (-1, "better"), "overdue_count": (-2, "better"),
        "machine_high_pressure_count": (-1, "better"), "makespan_hours": (-1000000, "better"),
        "total_tardiness_hours": (2, "worse"), "operator_high_pressure_count": (1, "worse"),
        "type_changeover_count": (1, "worse"), "changeover_count": (1000, "worse"),
        "changed_operation_count": (1000000, "worse"),
    }
    candidate_ref, run_ref = "b" * 48, "a" * 48
    supports = [{"kind": "operation", "ref": str(index).zfill(48), "candidate_ref": candidate_ref,
                 "drill": {"run_ref": run_ref, "candidate_ref": candidate_ref, "operation_ref": str(index).zfill(48)}}
                for index in range(3)]
    # 工时需求指标的支持与生产同形：推荐候选的剩余工序（kind=preparation），打开准备需求的剩余范围。
    remaining = [{"kind": "preparation", "ref": str(index).zfill(48), "candidate_ref": candidate_ref, "side": "selected",
                  "drill": {"run_ref": run_ref, "candidate_ref": candidate_ref, "comparison_tab": "preparation",
                            "detail_query": {"work_scope": "remaining"}}} for index in range(3)]
    compared = [str(index).zfill(48) for index in range(6)]
    entries = []
    for definition in definitions:
        value, direction = values.get(definition["key"], (0, "equal"))
        delta = {"value": value, "state": "comparable", "direction": direction,
                 "reference_value": 10, "selected_value": 10 + value}
        if definition["key"] == "scheduled_setup_hours":
            delta.update(value=-2, selected_value=8, state="different_coverage", direction="neutral")
        # 两条比较链只给交付指标传共同排齐集合（已排序、无重复），其余指标传空列表。
        entries.append(tradeoff_entry(definition, delta, scope=definition["scope"],
                                      supporting_refs=remaining if definition["source"] == "runtime_operation_effort" else supports,
                                      compared_batch_refs=compared if definition["group"] == "delivery" else []))
    original = deepcopy(entries)
    result = aggregate_tradeoffs(entries, definitions)
    assert len(result["all_differences"]) == len(definitions) == 52
    assert result["all_differences"] == original and entries == original
    assert [item["metric_key"] for item in result["benefits"]] == [
        "unplanned_operation_count", "overdue_count", "machine_high_pressure_count"]
    assert [item["metric_key"] for item in result["costs"]] == [
        "total_tardiness_hours", "operator_high_pressure_count", "type_changeover_count"]
    reduced = next(item for item in result["all_differences"] if item["metric_key"] == "scheduled_setup_hours")
    assert reduced["value"] == -2 and reduced["direction"] == "neutral"
    # 两侧计入的工序不同：只写实际增减；推荐候选有具体剩余工序才追加明细指引。
    assert reduced["text"] == "两侧计入的工序不同，新安排准备标准工时减少 2 小时。推荐方案未安排工序及已保存的工时见明细。"
    assert reduced["compared_batch_count"] == 0 and reduced["sample_compared_batch_refs"] == []
    assert reduced["supporting_refs"] == remaining
    overdue = next(item for item in result["all_differences"] if item["metric_key"] == "overdue_count")
    assert overdue["compared_batch_count"] == 6 and overdue["sample_compared_batch_refs"] == compared[:3]
    assert all(item["metric_key"] != "scheduled_setup_hours" for item in result["benefits"] + result["costs"])
    catalog = {definition["key"]: definition for definition in definitions}
    assert (catalog["machine_high_pressure_count"]["label"], catalog["machine_high_pressure_count"]["unit"]) == ("高负荷设备", "台")
    assert (catalog["operator_high_pressure_count"]["label"], catalog["operator_high_pressure_count"]["unit"]) == ("高负荷人员", "人")
    # 说明句的数与页面差值格（RunDecisionMetrics.jsx 的 deltaText）同一规则：读接口的原始差值，百分数是比率差乘 100，
    # 半位向远离零进位、千位分组；只有舍入后为零的非零差值才写“不到”。期望文字取自页面函数在 node 里的实算。
    for key, previous, selected, change in (
            ("machine_utilization_ratio", 7.8 / 8, 7.9 / 8, "增加 1.3 个百分点"),  # 8 小时班多占 6 分钟：1.25 个百分点
            ("machine_utilization_ratio", 7.7 / 8, 7.8 / 8, "增加 1.2 个百分点"),  # 原始差乘百是 1.2499999999999956
            ("machine_utilization_ratio", 16 / 160, 16.1 / 160, "增加 0.1 个百分点"),  # 160 小时多占 6 分钟：0.0625
            ("machine_utilization_ratio", 16 / 160, 15.95 / 160, "减少不到 0.1 个百分点"),  # 160 小时容量少占 3 分钟：0.03125
            ("machine_utilization_ratio", 0.5, 0.502, "增加 0.2 个百分点"),
            ("makespan_hours", 1, 0.999, "减少不到 0.01 小时"),
            ("makespan_hours", 10, 10.125, "增加 0.13 小时"),  # 恰好半位（7 分 30 秒）向远离零进位
            ("makespan_hours", 120.25, 1354.75, "增加 1,234.5 小时")):
        definition = catalog[key]
        delta = metric_delta(definition, metric_value(selected, member_unit="machine"), metric_value(previous, member_unit="machine"))
        item = tradeoff_entry(definition, delta, scope=definition["scope"], supporting_refs=[], compared_batch_refs=[])
        assert item["value"] == selected - previous and item["state"] == "comparable"
        assert item["text"] == definition["label"] + change + "。"


def test_selection_explanation_reads_the_saved_business_selection():
    basis = {"primary_objective": "min_changeover",
             "objective_field_order": {"min_changeover": ["failed_ops", "changeover_count", "makespan_hours"],
                                       "min_overdue": ["failed_ops", "overdue_count"]},
             "selected_score": [0, 1, None], "scoring_scope": {"is_complete": True, "components_known": True}}
    recorded = deepcopy(basis)
    explanation = selection_explanation(basis)
    assert explanation["headline"] == "按“最少换型次数”推荐本次找到的最佳完整方案。"
    rows = {item["key"]: item for item in explanation["entries"]}
    assert list(rows) == ["shared_objectives", "score_failed_ops", "score_changeover_count", "score_makespan_hours"]
    assert rows["shared_objectives"]["scope"] == "shared_search"
    assert (rows["score_changeover_count"]["label"], rows["score_changeover_count"]["selected_value"],
            rows["score_changeover_count"]["unit"]) == ("算法工种切换", 1, "次")
    assert rows["score_makespan_hours"]["state"] == "unavailable" and rows["score_makespan_hours"]["selected_value"] is None
    assert explanation["issues"] == [] and basis == recorded
    partial = selection_explanation(dict(basis, scoring_scope={"is_complete": False, "components_known": True}))
    assert partial["headline"] == "在本次已安排工序和完整批次范围内，按“最少换型次数”推荐最佳方案。" and partial["issues"] == []
    unknown = selection_explanation(dict(basis, scoring_scope={"is_complete": False, "components_known": False}))
    assert unknown["headline"] == "已保存算法选中的部分安排；所选范围缺少完整评分依据。"
    assert unknown["issues"] == [{"code": "score_components_unavailable", "message": "所选范围缺少完整评分分量。"}]


def test_operation_supports_keep_known_changes_and_removed_reference_arrangements(candidate_case, monkeypatch):
    """调整工序的支撑证据与调整计数读同一份保存比较：正式计划之后新增的工序、正式计划里有而候选因缺料未排的工序与换设备
    工序各指向持有安排的一侧；两侧都没有安排的工序不算调整。"""
    from datetime import datetime

    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.decision import operation_change_metrics_from_sql
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
    from tests.workbench.run_decision_support import add_pair, representative_archive
    from tests.workbench.test_material_stage_release import add_requirement

    case = candidate_case
    add_pair(case)
    removed_id = case.operation(seq=2)
    case.conn.commit()
    accepted = case.accept(key="decision-support-run-000001")
    first = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))["candidates"][0]["candidate_ref"]
    plan = service(case.conn).adopt(first, preview(case, first), "decision-support-adoption-01", INTENT)["data"]["official_plan"]
    # 采用后第二道工序缺料：分段齐套时这次排产不排它；B2 是正式计划之后新加的批次。
    add_requirement(case, removed_id, [])
    case.batch("B2")
    added_id = case.operation("B2")
    case.conn.commit()

    def change_machine(row):
        if row["op_id"] == case.op_id:
            row.update(machine_id="M2", operator_id="O2")

    run_ref, refs = representative_archive(case, monkeypatch, case.settings("B1", "B2", material_strategy="stage"),
                                           edits={0: change_machine})
    selected = refs[0]
    added, removed, machine_changed = (operation_ref(case, op_id) for op_id in (added_id, removed_id, case.op_id))
    definition = next(row for row in metric_definitions() if row["key"] == "changed_operation_count")
    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(comparison_mode="admission_official", selected_candidate_ref=selected),
        )
        supports = RecommendationSupport(source, selected)
        changed = supports.operations("changed_operation_count")
        assert {item["ref"]: item["side"] for item in changed} == {
            added: "selected", removed: "reference", machine_changed: "selected"}
        assert [item["ref"] for item in changed] == sorted(item["ref"] for item in changed)
        assert [item["ref"] for item in supports.operations("machine_change_count")] == [machine_changed]
        assert all(item["candidate_ref"] == item["drill"]["candidate_ref"] == selected for item in changed)
        formal_removed = next(item for item in changed if item["ref"] == removed)
        official_row = source.operation_arrangements("reference")[removed]["row_ref"]
        assert formal_removed["drill"]["reference_view"] is True and formal_removed["drill"]["plan_ref"] == plan["plan_ref"]
        assert formal_removed["drill"]["selected_row_ref"] == official_row
        metrics = operation_change_metrics_from_sql(source, selected)
        assert (metrics["changed_operation_count"]["value"], metrics["changed_operation_count"]["unknown_count"]) == (3, 0)
        assert (metrics["machine_change_count"]["value"], metrics["machine_change_count"]["unknown_count"]) == (1, 0)
        assert source.changeovers.events(selected) == []
        event_definition = next(row for row in metric_definitions() if row["key"] == "type_changeover_count")
        zero_events = supports.entries(event_definition, {"value": 0, "state": "comparable", "direction": "equal"})
        assert len(zero_events) == 1 and zero_events[0]["kind"] == "collection"
        assert zero_events[0]["drill"]["comparison_tab"] == "changeovers" and zero_events[0]["drill"]["detail_query"] == {}

        # 以所选方案自身为同次比较基准：两侧安排相同，缺料两侧都未排也不算调整，支撑证据只剩明细集合入口。
        own = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(selected_candidate_ref=selected, reference_candidate_ref=selected),
        )
        same = operation_change_metrics_from_sql(own, selected)
        assert (same["changed_operation_count"]["value"], same["changed_operation_count"]["unknown_count"]) == (0, 0)
        reads = []
        arrangements = DecisionSource.operation_arrangements
        with monkeypatch.context() as patch:
            patch.setattr(DecisionSource, "operation_arrangements", lambda self, key: (reads.append(key), arrangements(self, key))[1])
            own_supports = RecommendationSupport(own, selected)
            assert own_supports.operations("changed_operation_count") == own_supports.operations("machine_change_count") == []
            own_entries = own_supports.entries(definition, {"value": None, "reference_value": None, "selected_value": None,
                                                            "state": "unavailable", "direction": "neutral"})
        assert reads == []
        assert len(own_entries) == 1 and own_entries[0]["kind"] == "collection"
        assert own_entries[0]["candidate_ref"] == own_entries[0]["drill"]["selected_candidate_ref"] == selected
        assert own_entries[0]["drill"]["reference_candidate_ref"] == selected
        assert own_entries[0]["drill"]["comparison_tab"] == "operations" and own_entries[0]["drill"]["detail_query"] == {}

    basis = {"primary_objective": "min_changeover", "target_objectives": ["min_changeover"],
             "selected_candidate_ref": selected, "objective_winners": {"min_changeover": selected},
             "objective_winner_reasons": {"min_changeover": None}, "objective_field_order": {"min_changeover": []},
             "selected_score": [], "reason_code": "primary_objective_best_found",
             "scoring_scope": None, "evidence_state": "complete", "explanation": {"entries": [], "issues": []}}
    entry = tradeoff_entry(definition, {"value": None, "reference_value": None, "selected_value": None,
                                        "state": "unavailable", "direction": "neutral"},
                           scope=definition["scope"], supporting_refs=changed, compared_batch_refs=[])
    data = {"selection_basis": basis, "recommendation": {"state": "available", "recommendation_type": "partial", "headline": "synthetic",
            "current_comparison": {"benefits": [], "costs": [], "all_differences": [entry]}}}
    removed_export = [row for row in _explanations(data) if row["record_kind"] == "support" and row["相关明细永久编号"] == removed]
    assert removed_export and all(row["相关明细候选编号"] == selected for row in removed_export)
    filters = {row["相关明细筛选字段"]: row["相关明细筛选值"] for row in removed_export}
    assert filters["side"] == "reference" and filters["reference_view"] is True and filters["plan_ref"] == plan["plan_ref"]


def test_unspecified_due_is_excluded_from_common_completed_delivery(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='9999-12-31' WHERE batch_id='B1'")
    case.conn.commit()
    run_ref, refs = compute(case)
    client, _ = api(case)
    data = decision(client, run_ref, reference_candidate_ref=refs[-1], selected_candidate_ref=refs[0])["data"]
    _assert_summary_matches_full(decision_summary(client, run_ref,
        reference_candidate_ref=refs[-1], selected_candidate_ref=refs[0])["data"], data)
    recommendation = data["recommendation"]
    assert recommendation["candidate_ref"] == data["selection_basis"]["selected_candidate_ref"]
    assert recommendation["recommendation_type"] == "complete"
    assert recommendation["viewed_candidate_ref"] == refs[0]
    common = recommendation["current_comparison"]["common_completed_delivery"]
    assert common["batch_count"] == 1 and common["state"] == "not_applicable"
    assert common["delay_delta_hours"] is common["overdue_delta_count"] is None
    for side in ("before", "after"):
        assert common[side]["excluded_due_count"] == 1
        assert common[side]["total_tardiness_hours"] is common[side]["overdue_count"] is None


def test_recommendation_exports_include_complete_remaining_work_and_preserve_view_snapshot(candidate_case, monkeypatch):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1,due_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=2,unit_hours=3 WHERE id=?", (case.op_id,))
    operation_ids = {"B1": case.op_id}
    for number in range(2, 7):
        case.batch("B" + str(number), quantity=1, due_date="2026-09-10")
        operation_ids["B" + str(number)] = case.operation("B" + str(number), setup_hours=3, unit_hours=3)
    case.config(dispatch_mode="batch_order", sort_strategy="due_date_first")
    run_ref, refs = compute(case, case.settings(*("B" + str(number) for number in range(1, 7)), end_date="2026-09-09"))
    assert 1 <= len(refs) <= 3
    saved = json.loads(case.conn.execute(
        "SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (run_ref,)).fetchone()[0])["selection"]
    viewed_ref = saved["selected_candidate_ref"]
    reference_ref = next((ref for ref in refs if ref != viewed_ref), viewed_ref)
    assert set(saved["objective_winners"]) == set(saved["target_objectives"])
    assert set(saved["objective_winners"].values()) <= set(refs)
    from itertools import count

    from web import public_token_registry

    token_numbers = count(1)
    monkeypatch.setattr(public_token_registry.secrets, "token_urlsafe", lambda _size: "-" + format(next(token_numbers), "031x"))
    client, _ = api(case)
    document = decision_summary(client, run_ref, reference_candidate_ref=reference_ref, selected_candidate_ref=viewed_ref)
    data, snapshot = document["data"], document["meta"]["snapshot_ref"]
    recommendation = data["recommendation"]
    assert data["selection_basis"]["explanation"]["headline"] == "在本次已安排工序和完整批次范围内，按“最少超期”推荐最佳方案。"
    assert saved["scoring_scope"]["is_complete"] is False and saved["scoring_scope"]["components_known"] is True
    assert saved["scoring_scope"]["complete_batch_count"] == 1 and "complete_batch_refs" not in saved["scoring_scope"]
    assert recommendation["recommendation_type"] == "partial"
    assert recommendation["candidate_ref"] == data["selection_basis"]["selected_candidate_ref"]
    assert recommendation["viewed_candidate_ref"] == viewed_ref
    assert "selection_basis" not in recommendation
    scope = recommendation["completion_scope"]
    assert scope["complete_batch_count"] == 1 and scope["ordinary_incomplete_batch_count"] == 5
    assert scope["unplanned_operation_count"] == scope["remaining_work"]["operation_count"] == 5
    assert "sample_batch_refs" not in scope
    query = {"reference_candidate_ref": reference_ref, "selected_candidate_ref": viewed_ref, "snapshot_ref": snapshot}
    path = BASE + "/runs/" + run_ref + "/decision/export"
    csv_response = client.get(path, query_string=dict(query, section="recommendation", format="csv"))
    assert csv_response.status_code == 200, csv_response.get_data(as_text=True)
    rows = list(csv.DictReader(io.StringIO(csv_response.data.decode("utf-8-sig"))))
    assert rows and tuple(rows[0]) == RECOMMENDATION_CSV_HEADERS and len(rows[0]) == 93
    # 公共列：比较模式、基准类型、资源视角写页面叫法，读取时间与范围起止写空格；编号与版本照原值（读取编号以“-”开头，加撇）。
    assert "T" in document["meta"]["as_of"] and "T" in data["scope"]["range_start"]
    identity = {"排产编号": run_ref, "归档编号": data["capture_ref"], "读取编号": snapshot,
                "读取时间": document["meta"]["as_of"].replace("T", " "),
                "保存推荐候选编号": recommendation["candidate_ref"], "当前查看候选编号": viewed_ref,
                "查看基准编号": reference_ref, "比较模式": COMPARISON_MODE_LABELS["candidates"],
                "查看基准类型": BASELINE_KIND_LABELS["candidate"],
                "范围起点（含）": data["scope"]["range_start"].replace("T", " "),
                "范围终点（不含）": data["scope"]["range_end"].replace("T", " "),
                "资源视角": RESOURCE_VIEW_LABELS[data["scope"]["resource_view"]], "推荐版本": "decision-recommendation-v1"}
    for row in rows:
        assert {field: row[field] for field in identity} == {**identity, "读取编号": "'" + snapshot}
    basis = data["selection_basis"]
    fixed = {row["指标标识"]: row for row in rows if row["record_kind"] == "fixed_selection"}
    # 固定选择行的独立预期：从接口交出的 selection_basis 逐项手取（不借导出写者展开）——路径、名称与保存的原值
    # （目标键、候选编号、缺项原因、评分指标顺序、评分、选择原因）。None 才是未保存；评分 0 是已保存的数。
    expected_fixed = {"primary_objective": ("主目标", basis["primary_objective"]),
                      "selected_candidate_ref": ("本轮推荐候选编号", basis["selected_candidate_ref"]),
                      "reason_code": ("选择原因", basis["reason_code"])}
    for position, objective in enumerate(basis["target_objectives"]):
        expected_fixed.update({
            f"target_objectives[{position}]": ("目标方向", objective),
            "objective_winners." + objective: ("各方向代表候选编号", basis["objective_winners"][objective]),
            "objective_winner_reasons." + objective: ("各方向代表缺项原因", basis["objective_winner_reasons"][objective])})
        expected_fixed.update({f"objective_field_order.{objective}[{order}]": ("各方向评分指标顺序", field)
                               for order, field in enumerate(basis["objective_field_order"][objective])})
    expected_fixed.update({f"selected_score[{position}]": ("主目标保存评分", score)
                           for position, score in enumerate(basis["selected_score"])})
    assert set(fixed) == set(expected_fixed)
    for field_path, (name, value) in expected_fixed.items():
        row = fixed[field_path]
        # 固定选择行按 record_kind 取义：范围、状态写中文；CSV 里文字原样、数按数读回、未保存写空串。
        assert (row["名称"], row["范围"], row["状态"]) == (name, "共同优化的推荐规则", "未保存" if value is None else "已保存")
        if value is None or type(value) is str:
            assert row["比较对象值"] == ("" if value is None else value), field_path
        else:
            assert float(row["比较对象值"]) == value, field_path
    [conclusion] = [row for row in rows if row["record_kind"] == "conclusion"]
    assert (conclusion["范围"], conclusion["状态"], conclusion["比较对象值"]) == (
        METRIC_SCOPE_LABELS["full_admission"], "已有推荐方案", "有工序未排齐")
    differences = {row["指标标识"]: row for row in rows if row["record_kind"] == "difference"}
    assert len(differences) == 52
    definitions = {entry["key"]: entry for entry in data["metric_definitions"]}
    for entry in recommendation["current_comparison"]["all_differences"]:
        exported = differences[entry["metric_key"]]
        assert entry["metric_version"] == definitions[entry["metric_key"]]["metric_version"]
        assert exported["指标版本"] == entry["metric_version"]
        assert exported["范围"] == METRIC_SCOPE_LABELS[entry["scope"]] and exported["来源"] == METRIC_SOURCE_LABELS[entry["source"]]
        assert exported["状态"] == RECOMMENDATION_STATE_LABELS[entry["state"]]
        # 没有差值写“完整差值待确认”，有数（含 0）才写方向词表的中文。
        assert exported["变化方向"] == ("完整差值待确认" if entry["value"] is None else DECISION_DIRECTION_LABELS[entry["direction"]])
        assert exported["说明"] == entry["text"]
        for field, key in (("基准值", "reference_value"), ("比较对象值", "selected_value"), ("差值", "value")):
            if entry[key] is None:
                assert exported[field] == ""
            elif entry["unit"] == "%":
                # 比例写成百分点：乘 100 后按十位小数取整，二进制浮点尾巴不进文件。
                assert float(exported[field]) == round(entry[key] * 100, 10)
            else:
                assert float(exported[field]) == entry[key]
    supports = [row for row in rows if row["record_kind"] == "support"]
    support_targets = {(entry["metric_key"], support["ref"] or ""): support["drill"]["candidate_ref"]
                       for entry in recommendation["current_comparison"]["all_differences"] for support in entry["supporting_refs"]}
    assert supports and all(row["相关明细候选编号"] == support_targets[row["指标标识"], row["相关明细永久编号"]] for row in supports)
    completion_rows = [row for row in rows if row["record_kind"] == "completion_set"]
    assert len(completion_rows) == len(refs) * 6
    expected_batches = {case.ref("batch", "B" + str(number)) for number in range(1, 7)}
    for ref in refs:
        candidate_rows = [row for row in completion_rows if row["候选永久编号"] == ref]
        assert len(candidate_rows) == 6 and {row["批次永久编号"] for row in candidate_rows} == expected_batches
        assert sum(row["安排分类"] == DELIVERY_COMPLETION_STATE_LABELS["complete"] for row in candidate_rows) == 1
        assert all(row["预计完工"] == row["拖期小时"] == "" for row in candidate_rows
                   if row["安排分类"] == DELIVERY_COMPLETION_STATE_LABELS["incomplete"])
        assert all(row["安排来源类型"] == BASELINE_KIND_LABELS["candidate"] and row["来源可用"] == "是"
                   and row["交期状态"] == DUE_STATE_LABELS["specified"] for row in candidate_rows)
        assert {row["双方工序都已排齐"] for row in candidate_rows} <= {"是", "否"}
        finishes = [row["预计完工"] for row in candidate_rows if row["预计完工"]]
        assert finishes and all(" " in finish and "T" not in finish for finish in finishes)
    remaining = [row for row in rows if row["record_kind"] == "remaining_work"]
    assert len(remaining) == len(refs) * 5 and {row["候选永久编号"] for row in remaining} == set(refs)
    for row in remaining:
        code = row["批次编号"]
        assert row["工序永久编号"] == operation_ref(case, operation_ids[code])
        assert float(row["需求目标量"]) == float(row["执行目标量"]) == 1
        assert float(row["准备标准工时"]) == (2 if code == "B1" else 3)
        assert float(row["加工标准工时"]) == 3
        assert float(row["所需标准工时"]) == (5 if code == "B1" else 6)
        assert row["工序安排状态"] == PREPARATION_ALLOCATION_LABELS["unplanned"]
        assert row["需求来源类型"] == EFFORT_EVIDENCE_SOURCE_LABELS["run"]
        assert row["排产时安排状态"] == ADMISSION_STATUS_LABELS["eligible"] and row["排产时说明"] == "无"
        assert row["需求来源排产编号"] == run_ref and row["需求来源候选编号"] == ""
        assert row["需求来源正式版本"] == ""
    assert csv_response.headers["X-Workbench-Snapshot-Ref"] == snapshot
    assert csv_response.headers["X-Workbench-Run-Ref"] == run_ref
    assert int(csv_response.headers["X-Workbench-Row-Count"]) == len(rows)
    xlsx_response = client.get(path, query_string=dict(query, section="recommendation", format="xlsx"))
    assert xlsx_response.status_code == 200
    book = load_workbook(io.BytesIO(xlsx_response.data), read_only=True, data_only=False)
    try:
        assert book.sheetnames == ["推荐说明", "工序安排", "剩余需求", "指标计算方式", "比较范围"]
        header_lists = {"推荐说明": RECOMMENDATION_HEADERS, "工序安排": COMPLETION_HEADERS, "剩余需求": REMAINING_HEADERS}
        assert [len(headers) for headers in header_lists.values()] == [36, 35, 58]
        explanation_rows = book["推荐说明"].iter_rows(min_row=2, max_col=len(RECOMMENDATION_HEADERS))
        index = {field: i for i, field in enumerate(RECOMMENDATION_HEADERS)}
        fixed_cells = {}
        for values in explanation_rows:
            if values[index["record_kind"]].value == "difference":
                key = values[index["指标标识"]].value
                assert values[index["指标版本"]].value == definitions[key]["metric_version"]
                assert values[index["指标版本"]].data_type == "s"
            elif values[index["record_kind"]].value == "fixed_selection":
                fixed_cells[values[index["指标标识"]].value] = values
        assert set(fixed_cells) == set(expected_fixed)
        for field_path, (name, value) in expected_fixed.items():
            values = fixed_cells[field_path]
            assert (values[index["名称"]].value, values[index["状态"]].value) == (name, "未保存" if value is None else "已保存")
            # XLSX 保留原类型：文字是文本格、评分是数值格，未保存的格为空。
            cell = values[index["比较对象值"]]
            if value is None:
                assert cell.value is None, field_path
            else:
                assert (cell.value, cell.data_type) == (value, "s" if type(value) is str else "n"), field_path
        for title, headers in header_lists.items():
            assert tuple(cell.value for cell in next(book[title].iter_rows())) == headers
            cells = next(book[title].iter_rows(min_row=2))
            assert cells[headers.index("读取编号")].value == snapshot
            assert cells[headers.index("读取编号")].data_type == "s"
        remaining_rows = list(book["剩余需求"].iter_rows(max_col=len(REMAINING_HEADERS)))
        assert len(remaining_rows) == len(refs) * 5 + 1
        indexed = {cell.value: index for index, cell in enumerate(remaining_rows[0])}
        for values in remaining_rows[1:]:
            cells = {field: values[index] for field, index in indexed.items()}
            assert cells["工序永久编号"].data_type == "s" and cells["批次编号"].data_type == "s"
            assert cells["需求目标量"].value == cells["执行目标量"].value == 1
            assert cells["需求目标量"].data_type == cells["执行目标量"].data_type == "n"
            code = cells["批次编号"].value
            assert cells["准备标准工时"].value == (2 if code == "B1" else 3)
            assert cells["加工标准工时"].value == 3
            assert cells["所需标准工时"].value == (5 if code == "B1" else 6)
            assert cells["所需标准工时"].data_type == "n"
            assert cells["需求来源候选编号"].value is None
            assert cells["需求来源正式版本"].value is None
            assert (cells["来源可用"].value, cells["来源可用"].data_type) == ("是", "s")
        assert int(xlsx_response.headers["X-Workbench-Row-Count"]) == sum(
            sum(1 for _ in book[name].iter_rows()) - 1 for name in ("推荐说明", "工序安排", "剩余需求"))
    finally:
        book.close()
    all_response = client.get(path, query_string=dict(query, section="all", format="xlsx"))
    assert all_response.status_code == 200
    process_sheets = ["共同计算", "目标预算", "进步事件", "搜索动作", "搜索阶段", "评价范围", "范围成员", "真实桥接"]
    book = load_workbook(io.BytesIO(all_response.data), read_only=True, data_only=True)
    try:
        assert book.sheetnames == ["方案总览", "批次影响", "工序变化", "资源影响", "覆盖工序", "准备需求", "工种切换",
                                   "推荐说明", "工序安排", "剩余需求", *process_sheets, "指标计算方式", "比较范围"]
    finally:
        book.close()
    day_query = {"reference_candidate_ref": reference_ref, "selected_candidate_ref": viewed_ref, "resource_kind": "machine",
                 "resource_ref": data["scope"]["resource_refs"]["machine"][0]}
    days = client.get(BASE + "/runs/" + run_ref + "/decision/resource-days", query_string=day_query)
    assert days.status_code == 200, days.get_json()
    day_snapshot = days.get_json()["meta"]["snapshot_ref"]
    all_days = client.get(path, query_string=dict(day_query, snapshot_ref=day_snapshot, section="all",
                                                 filter_section="resource-days", format="xlsx"))
    assert all_days.status_code == 200, all_days.get_json()
    book = load_workbook(io.BytesIO(all_days.data), read_only=True, data_only=True)
    try:
        assert book.sheetnames == ["方案总览", "批次影响", "工序变化", "资源影响", "资源逐日", "资源冲突", "覆盖工序",
                                   "准备需求", "工种切换", "推荐说明", "工序安排", "剩余需求", *process_sheets, "指标计算方式", "比较范围"]
    finally:
        book.close()
    _assert_summary_matches_full(data, decision(client, run_ref,
        reference_candidate_ref=reference_ref, selected_candidate_ref=viewed_ref)["data"])
    changed_reference = {key: value for key, value in query.items() if key != "reference_candidate_ref"}
    stale = client.get(path, query_string=dict(changed_reference, comparison_mode="admission_official", section="recommendation", format="csv"))
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"


def test_recommendation_changeover_supports_locate_exact_gantt_segment_and_export_index(candidate_case):
    """具体切换事件的推荐依据直达甘特并带齐分段序号（含 0），仅在导出表白名单中同步保留。"""
    from datetime import datetime

    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
    from tests.workbench.run_decision_support import add_pair

    case = candidate_case
    day = "2026-09-09"
    add_pair(case)
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','精车')")
    for machine_id in ("M1", "M2"):
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T2')", (machine_id,))
    case.batch("B2", quantity=3)
    op_b2 = case.operation("B2", seq=1, op_type_id="T2", op_type_name="精车", setup_hours=0, unit_hours=1)
    # B1 第 2 道（T2，未报工）让下一轮仍有可排工序。
    case.operation("B1", seq=2, op_type_id="T2", op_type_name="精车")
    case.conn.commit()
    first_accepted = case.accept(key="rec-changeover-seg-run-1", settings=case.settings("B1", "B2", start_date=day))
    first_result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
        first_accepted["run_ref"], admit_claim=nullcontext(True))
    assert first_result is not None
    version = service(case.conn).adopt(
        first_result["candidates"][0]["candidate_ref"],
        preview(case, first_result["candidates"][0]["candidate_ref"]),
        "rec-changeover-seg-adopt-1",
        INTENT,
    )["data"]["official_plan"]["version"]
    m1, m2 = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1, o2 = case.ref("operator", "O1"), case.ref("operator", "O2")
    for op_id, first_hour in ((case.op_id, 8), (op_b2, 9)):
        for quantity, hour, machine, operator in ((1, first_hour, m1, o1), (2, first_hour + 1, m2, o2)):
            outcome = case.command("create", case.task(version, op_id), case.values(
                quantity, actual_start=f"{day}T{hour:02d}:00:00", actual_end=f"{day}T{hour + 1:02d}:00:00",
                effective_processing_hours=1.0, actual_machine_ref=machine, actual_operator_ref=operator))
            assert outcome["result"] == "committed", outcome
    second_accepted = case.accept(
        key="rec-changeover-seg-run-2",
        settings=case.settings("B1", "B2", start_date=day, completed_policy="preserve_actuals"),
    )
    second_result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
        second_accepted["run_ref"], admit_claim=nullcontext(True))
    assert second_result is not None and second_result["state"] == "complete", second_result
    run_ref = second_result["run_ref"]
    selected_ref = second_result["candidates"][0]["candidate_ref"]
    client, _ = api(case)
    summary_doc = decision_summary(client, run_ref, selected_candidate_ref=selected_ref, reference_candidate_ref=selected_ref)
    data, snapshot = summary_doc["data"], summary_doc["meta"]["snapshot_ref"]
    changeover_entry = next(
        item for item in data["recommendation"]["current_comparison"]["all_differences"]
        if item["metric_key"] == "type_changeover_count"
    )
    supports = changeover_entry["supporting_refs"]
    assert len(supports) == 2
    by_machine = {item["drill"]["resource_ref"]: item for item in supports}
    assert set(by_machine) == {m1, m2}
    next_op_ref = operation_ref(case, op_b2)
    next_row_refs = {item["drill"]["selected_row_ref"] for item in supports}
    assert len(next_row_refs) == 1
    [next_row_ref] = next_row_refs
    assert len({item["ref"] for item in supports}) == 2
    for machine, segment in ((m1, 0), (m2, 1)):
        support = by_machine[machine]
        drill = support["drill"]
        assert support["kind"] == "changeover" and support["side"] == "selected"
        assert "comparison_tab" not in drill and "detail_query" not in drill
        assert "selected_candidate_ref" not in drill
        assert drill["resource_kind"] == "machine" and drill["resource_ref"] == machine
        assert drill["operation_ref"] == next_op_ref and drill["selected_row_ref"] == next_row_ref
        assert support["ref"].startswith(f"selected:{machine}:") and support["ref"].endswith(f":{next_row_ref}:{segment}")
        assert drill["selected_segment_index"] == segment
        assert drill["candidate_ref"] == data["recommendation"]["candidate_ref"]

    csv_response = client.get(
        BASE + "/runs/" + run_ref + "/decision/export",
        query_string={
            "selected_candidate_ref": selected_ref,
            "reference_candidate_ref": selected_ref,
            "snapshot_ref": snapshot,
            "section": "recommendation",
            "format": "csv",
        },
    )
    assert csv_response.status_code == 200, csv_response.get_data(as_text=True)
    rows = list(csv.DictReader(io.StringIO(csv_response.data.decode("utf-8-sig"))))
    seg_rows = [
        row for row in rows
        if row["record_kind"] == "support"
        and row["指标标识"] == "type_changeover_count"
        and row["相关明细筛选字段"] == "selected_segment_index"
    ]
    assert {row["相关明细筛选值"] for row in seg_rows} == {"0", "1"}
    assert {row["相关明细永久编号"] for row in seg_rows} == {item["ref"] for item in supports}
    assert len({row["相关明细永久编号"] for row in seg_rows}) == 2
    assert all(row["相关明细页签"] == "gantt" for row in seg_rows)


def test_recommendation_stability_and_changeover_supports_skip_arrangements_and_keep_point_and_predecessor_drills(
    candidate_case, monkeypatch
):
    """稳定性证据与换型证据在默认决策摘要上零加载 arrangements_json / operation_arrangements / task_intervals，
    逐字段与全量安排钻取一致，且保留点事件 +1us 边界与换型明细页范围外前序工序钻取。"""
    from datetime import datetime, timedelta

    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.facts.decision_read_models import task_bounds as resolve_task_bounds
    from core.services.workbench.run.decision_changeovers import changeover_event_drill
    from core.services.workbench.run.decision_impact import drill_target
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
    from tests.workbench.run_decision_support import representative_archive

    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','设备M2')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','人员O2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T2')")
    case.conn.execute("UPDATE Batches SET quantity=1, due_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M1', operator_id='O1', unit_hours=1.0 WHERE id=?", (case.op_id,))
    # B1（T1）固定先排在 M1 作为正式计划的范围外前序；B2 只有 3 道工序（确保全量落在 LIMIT 3 内）：
    # seq=1（T2 在 M1，正式计划里跟在 B1 后形成范围外前序换型）、
    # seq=2（T1 在正式计划用 M2，第二轮挪到 M1 同时触发换设备与候选侧换型）、
    # seq=3（采用后追加的零时长点事件工序）。
    case.batch("B2", quantity=1, due_date="2026-09-10")
    op_first = case.operation("B2", seq=1, op_type_id="T2", op_type_name="Drilling", unit_hours=1.0, machine_id="M1", operator_id="O1")
    op_changeover = case.operation("B2", seq=2, op_type_id="T1", op_type_name="Turning", unit_hours=1.0, machine_id="M2", operator_id="O2")
    case.config(dispatch_mode="batch_order", sort_strategy="due_date_first")
    case.conn.commit()

    # 先采用一版正式计划（B1 -> B2.op_first 在 M1，B2.op_changeover 在 M2）。
    first_accepted = case.accept(key="rec-zero-decode-v1", settings=case.settings("B1", "B2", start_date="2026-09-09"))
    first_result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
        first_accepted["run_ref"], admit_claim=nullcontext(True))
    assert first_result is not None and first_result["state"] == "complete"
    v1_ref = first_result["candidates"][0]["candidate_ref"]
    service(case.conn).adopt(v1_ref, preview(case, v1_ref), "rec-zero-decode-adopt-v1", INTENT)

    # 采用后再给 B2 追加一道零时长点事件工序（setup=0, unit=0），第二轮排产只选 B2（总计 3 道工序）。
    op_point = case.operation("B2", seq=3, op_type_id="T2", op_type_name="Drilling", setup_hours=0.0, unit_hours=0.0,
                              machine_id="M2", operator_id="O2")
    case.conn.commit()

    def edit_candidate(row):
        if row["op_id"] == op_point:
            row.update(machine_id="M2", operator_id="O2")
            row["end_time"] = row["start_time"]
        elif row["op_id"] == op_first:
            row.update(machine_id="M1", operator_id="O1")
        elif row["op_id"] == op_changeover:
            row.update(machine_id="M1", operator_id="O1")

    run_ref, refs = representative_archive(
        case, monkeypatch, case.settings("B2", start_date="2026-09-09"), edits={0: edit_candidate},
    )
    selected = refs[0]
    point_op_ref = operation_ref(case, op_point)
    changeover_op_ref = operation_ref(case, op_changeover)

    # 默认决策摘要全程零读 arrangements_json / official_arrangements_json，零调用 operation_arrangements / task_intervals。
    client, statements = api(case)
    arr_calls, interval_calls = [], []
    orig_arr = DecisionSource.operation_arrangements
    orig_intervals = DecisionSource.task_intervals
    with monkeypatch.context() as patch:
        patch.setattr(DecisionSource, "operation_arrangements", lambda self, key: (arr_calls.append(key), orig_arr(self, key))[1])
        patch.setattr(DecisionSource, "task_intervals", lambda self, key: (interval_calls.append(key), orig_intervals(self, key))[1])
        summary_doc = decision_summary(
            client, run_ref, comparison_mode="admission_official", selected_candidate_ref=selected
        )
    assert summary_doc["ok"] is True
    assert arr_calls == [] and interval_calls == []
    assert not any("arrangements_json" in sql for sql in statements)

    diffs = {item["metric_key"]: item for item in summary_doc["data"]["recommendation"]["current_comparison"]["all_differences"]}
    stability_supports = diffs["changed_operation_count"]["supporting_refs"]
    machine_supports = diffs["machine_change_count"]["supporting_refs"]
    changeover_supports = diffs["type_changeover_count"]["supporting_refs"]
    assert {point_op_ref, changeover_op_ref} <= {item["ref"] for item in stability_supports}
    assert [item["ref"] for item in machine_supports] == [changeover_op_ref]
    assert len(changeover_supports) == 1 and changeover_supports[0]["drill"]["operation_ref"] == changeover_op_ref

    # 与基于全量 operation_arrangements + task_intervals 计算出的钻取逐字段比对。
    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(comparison_mode="admission_official", selected_candidate_ref=selected),
        )
        sel_arr = source.operation_arrangements(selected)
        sel_intervals = source.task_intervals(selected)
        ref_arr = source.operation_arrangements("reference")
        ref_intervals = source.task_intervals("reference")
        for item in stability_supports:
            before = item["side"] == "reference"
            task = (ref_arr if before else sel_arr)[item["ref"]]
            intervals = ref_intervals if before else sel_intervals
            expected = drill_target(
                source,
                batch_ref=task["batch_ref"],
                operation_ref=task["operation_ref"],
                before=before,
                window_bounds=source.window_bounds,
                task_bounds=resolve_task_bounds([task], intervals),
            )
            assert expected is not None
            expected["candidate_ref"] = selected
            expected.update(resource_view=source.resource_view, selected_row_ref=task["row_ref"])
            assert item["drill"] == expected

        event = source.changeovers.events(selected)[0]
        next_task = sel_arr[event["next_operation_ref"]]
        expected_changeover_drill = changeover_event_drill(
            source,
            event,
            prefix="next",
            side="selected",
            candidate_ref=selected,
            batch_ref=next_task["batch_ref"],
            operation_ref=next_task["operation_ref"],
            row_ref=next_task["row_ref"],
            window_bounds=source.window_bounds,
            task_bounds=resolve_task_bounds([next_task], sel_intervals),
        )
        assert changeover_supports[0]["drill"] == expected_changeover_drill

        # 点事件在窗口终点时，稳定性证据的 +1us 边界仍然完整保留。
        point_dt = sel_intervals[sel_arr[point_op_ref]["row_ref"]][0]
        assert sel_intervals[sel_arr[point_op_ref]["row_ref"]] == (point_dt, point_dt)
        narrow = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(
                comparison_mode="admission_official",
                selected_candidate_ref=selected,
                range_start=(point_dt - timedelta(hours=1)).isoformat(),
                range_end=point_dt.isoformat(),
            ),
        )
        narrow_point = next(
            item for item in RecommendationSupport(narrow, selected).operations("changed_operation_count")
            if item["ref"] == point_op_ref
        )
        assert narrow_point["drill"]["range_end"] == (point_dt + timedelta(microseconds=1)).isoformat()
        assert narrow_point["drill"]["drill_range_adjusted"] is True

        # 换型明细页：所选侧与正式侧均能准确钻取前序与后序工序，正式侧范围外前序（B1）自动切到 full_candidate。
        detail_events, total = source.changeovers.paged_impacts(
            {"event_side": "all", "machine_ref": None, "sort": "next_start", "order": "asc"},
            offset=0,
            size=10,
        )
        assert total >= 2
        sel_detail = next(row for row in detail_events if row["event_side"] == "selected")
        assert sel_detail["drill"]["previous"]["operation_ref"] == operation_ref(case, op_first)
        assert sel_detail["drill"]["previous"]["resource_view"] == "selected_batches"
        assert sel_detail["drill"]["next"]["operation_ref"] == changeover_op_ref
        assert sel_detail["drill"]["next"]["resource_view"] == "selected_batches"
        ref_out_of_scope = next(
            row for row in detail_events
            if row["event_side"] == "reference" and row["previous"]["operation_ref"] == operation_ref(case, case.op_id)
        )
        assert ref_out_of_scope["drill"]["previous"]["resource_view"] == "full_candidate"
        assert ref_out_of_scope["drill"]["previous"]["reference_view"] is True
        assert ref_out_of_scope["drill"]["next"]["operation_ref"] == operation_ref(case, op_first)
        assert ref_out_of_scope["drill"]["next"]["resource_view"] == "selected_batches"


def test_requirement_exports_name_external_merge_rules_and_leave_internal_cells_empty(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE BatchOperations SET unit_hours=2.5 WHERE id=?", (case.op_id,))
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(case.conn, "ExternalGroups", dict(group_id="EG", part_no="P1", start_seq=2, end_seq=3,
               merge_mode="merged", total_days=1, supplier_id="S1"))
    insert_row(case.conn, "ExternalGroups", dict(group_id="EG2", part_no="P1", start_seq=4, end_seq=4,
               merge_mode="separate", supplier_id="S1"))
    external = {}
    for seq, group, days in ((2, "EG", None), (3, "EG", None), (4, "EG2", 1.0)):
        insert_row(case.conn, "PartOperations", dict(part_no="P1", seq=seq, op_type_id="EXT", op_type_name="Heat treatment",
                   source="external", supplier_id="S1", ext_group_id=group, ext_days=days, setup_hours=None, unit_hours=None,
                   status="active"))
        external[seq] = case.operation(seq=seq, op_type_id="EXT", op_type_name="Heat treatment", source="external",
                                       supplier_id="S1", machine_id=None, operator_id=None, setup_hours=None, unit_hours=None,
                                       ext_days=days)
    case.conn.commit()
    run_ref, refs = compute(case, case.settings(end_date="2026-09-09"))
    client, _ = api(case)
    query = {"reference_candidate_ref": refs[0], "selected_candidate_ref": refs[0]}
    preparation = detail(client, run_ref, "preparation", **query)
    saved_modes = {row["sequence"]: row["after"]["external_merge_mode"] for row in preparation["data"]["items"]}
    assert saved_modes == {1: None, 2: "merged", 3: "merged", 4: "separate"}
    labels = {"1": "", "2": "合并设置", "3": "合并设置", "4": "分别设置"}
    path = BASE + "/runs/" + run_ref + "/decision/export"
    response = client.get(path, query_string=dict(query, snapshot_ref=preparation["meta"]["snapshot_ref"], section="preparation", format="csv"))
    assert response.status_code == 200, response.get_json()
    exported = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
    assert {row["工序号"]: (row["基准外协合并模式"], row["所选外协合并模式"]) for row in exported} == {
        sequence: (label, label) for sequence, label in labels.items()}
    # 逐道变化方向：有数（含 0）照词表写；排产时没有正式计划，差值为空，写“完整差值待确认”。
    fields = (("准备", "setup_standard_hours"), ("加工", "processing_standard_hours"), ("所需标准", "required_standard_hours"))
    written = set()
    for compared in (query, {"selected_candidate_ref": refs[0], "comparison_mode": "admission_official"}):
        document = detail(client, run_ref, "preparation", **compared)
        response = client.get(path, query_string=dict(compared, snapshot_ref=document["meta"]["snapshot_ref"], section="preparation", format="csv"))
        assert response.status_code == 200, response.get_json()
        directions = {}
        for item in document["data"]["items"]:
            for name, field in fields:
                delta = item["deltas"][field]
                directions[str(item["sequence"]), name] = "完整差值待确认" if delta["value"] is None else DECISION_DIRECTION_LABELS[delta["direction"]]
        assert {(row["工序号"], name): row[name + "工时变化方向"]
                for row in csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))) for name, _ in fields} == directions
        written |= set(directions.values())
    assert written == {"持平", "完整差值待确认"}
    summary = decision_summary(client, run_ref, **query)
    response = client.get(path, query_string=dict(query, snapshot_ref=summary["meta"]["snapshot_ref"], section="recommendation", format="csv"))
    assert response.status_code == 200, response.get_json()
    remaining = [row for row in csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))) if row["record_kind"] == "remaining_work"]
    # 内制工序做到窗口当天快收工，外协三道都排不进窗口，留作剩余需求。
    assert {row["工序永久编号"]: row["外协合并模式"] for row in remaining} == {
        operation_ref(case, external[seq]): labels[str(seq)] for seq in (2, 3, 4)}
